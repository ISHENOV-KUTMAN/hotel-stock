"""在庫・発注ロジックのテスト。実行: pytest
テストは一時ファイルのDBを使うので、本物の stock.db には影響しません。
"""
from datetime import date, timedelta

import pytest

import app as hotel

TODAY = date.today()


def days(n):
    return (TODAY + timedelta(days=n)).isoformat()


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = tmp_path / "test.db"
    monkeypatch.setattr(hotel, "DB", str(path))
    monkeypatch.setenv("ADMIN_PASSWORD", "test-admin-password")
    monkeypatch.setenv("STAFF_PASSWORD", "test-staff-password")
    hotel.init_db()
    return str(path)


@pytest.fixture
def conn(db_path):
    c = hotel.get_db()
    yield c
    c.close()


@pytest.fixture
def client(db_path):
    hotel.app.config["TESTING"] = True
    c = hotel.app.test_client()
    with c.session_transaction() as s:   # 管理者としてログイン済みにする
        s["user"], s["role"] = "admin", "admin"
    return c


def make_item(conn, name="テスト品", category="アメニティ", shelf_life_days=None):
    cur = conn.execute(
        "INSERT INTO items (name, category, stock, per_guest, min_stock, lead_days, shelf_life_days) "
        "VALUES (?,?,0,1,10,2,?)", (name, category, shelf_life_days))
    conn.commit()
    return cur.lastrowid


def add_lot(conn, item_id, qty, expiry):
    conn.execute(
        "INSERT INTO inventory_batches (item_id, qty, received_date, expiry_date) VALUES (?,?,?,?)",
        (item_id, qty, days(-1), expiry))
    hotel.sync_item_stock(conn, item_id)
    conn.commit()


def lots(conn, item_id):
    return [(r["qty"], r["expiry_date"]) for r in conn.execute(
        "SELECT qty, expiry_date FROM inventory_batches WHERE item_id = ? AND qty > 0 "
        "ORDER BY expiry_date IS NULL, expiry_date", (item_id,))]


def stock_of(conn, item_id):
    return conn.execute("SELECT stock FROM items WHERE id = ?", (item_id,)).fetchone()["stock"]


# ---------- 有効人数（係数） ----------
def test_effective_guests_applies_both_factors(conn):
    conn.execute("INSERT INTO reservations (date, guests, age_group, group_type) VALUES (?,?,?,?)",
                 (days(0), 10, "20代", "団体"))
    conn.commit()
    eff = hotel.effective_guests(conn, TODAY, TODAY)
    assert eff[days(0)] == pytest.approx(10 * 1.2 * 1.1)   # 団体1.2 × 20代1.1


def test_unknown_factor_counts_as_one(conn):
    conn.execute("INSERT INTO reservations (date, guests, age_group, group_type) VALUES (?,?,?,?)",
                 (days(0), 10, "不明", ""))
    conn.commit()
    assert hotel.effective_guests(conn, TODAY, TODAY)[days(0)] == pytest.approx(10)


# ---------- ロット（期限つき在庫）と先入れ先出し ----------
def test_consume_uses_earliest_expiry_first(conn):
    item = make_item(conn)
    add_lot(conn, item, 10, days(5))
    add_lot(conn, item, 10, days(20))
    used = hotel.consume_inventory(conn, item, 12, TODAY)
    conn.commit()
    assert used == 12
    assert lots(conn, item) == [(8, days(20))]       # 期限が近いほうから先に使う


def test_consume_skips_expired_lots(conn):
    item = make_item(conn)
    add_lot(conn, item, 10, days(-1))                # 期限切れ
    add_lot(conn, item, 5, None)                     # 期限なし
    used = hotel.consume_inventory(conn, item, 8, TODAY)
    conn.commit()
    assert used == 5                                 # 使えるのは5個だけ
    assert (10, days(-1)) in lots(conn, item)        # 期限切れは減らない


def test_ensure_batches_prevents_stock_loss(conn):
    """スクリプトで在庫だけ追加した品目が、消費時に0にならないこと（過去のバグ）"""
    cur = conn.execute(
        "INSERT INTO items (name, category, stock, per_guest, min_stock, lead_days) "
        "VALUES ('新品目', 'アメニティ', 100, 1, 10, 2)")
    conn.commit()
    item = cur.lastrowid
    hotel.ensure_inventory_batches(conn)
    hotel.consume_inventory(conn, item, 30, TODAY)
    conn.commit()
    assert stock_of(conn, item) == 70


def test_add_batch_merges_same_expiry(conn):
    item = make_item(conn)
    hotel.add_inventory_batch(conn, item, 10, days(7))
    hotel.add_inventory_batch(conn, item, 5, days(7))
    conn.commit()
    assert lots(conn, item) == [(15, days(7))]


def test_add_batch_uses_shelf_life_when_no_expiry(conn):
    item = make_item(conn, category="食材", shelf_life_days=10)
    hotel.add_inventory_batch(conn, item, 20)
    conn.commit()
    assert lots(conn, item) == [(20, days(10))]


# ---------- 画面（ルート） ----------
def test_index_requires_login(db_path):
    res = hotel.app.test_client().get("/")
    assert res.status_code == 302 and "/login" in res.headers["Location"]


def test_order_then_receive_adds_stock(client, conn):
    item = make_item(conn)
    client.post("/order/place", data={"item_id": str(item), "qty": "25"})
    order = conn.execute("SELECT * FROM orders WHERE item_id = ?", (item,)).fetchone()
    assert order["status"] == "ordered" and order["qty"] == 25

    client.post(f"/orders/{order['id']}/receive", data={"expiry": days(30)})
    assert stock_of(conn, item) == 25
    assert lots(conn, item) == [(25, days(30))]
    status = conn.execute("SELECT status FROM orders WHERE id = ?", (order["id"],)).fetchone()["status"]
    assert status == "received"


def test_hk_apply_only_once_per_day(client, conn):
    conn.execute("INSERT INTO reservations (date, guests, age_group, group_type) VALUES (?,?,?,?)",
                 (days(0), 10, "30代", "個人"))
    conn.commit()
    toothbrush = conn.execute("SELECT id FROM items WHERE name = '歯ブラシ'").fetchone()["id"]
    before = stock_of(conn, toothbrush)

    client.post("/hk/apply")
    after_first = stock_of(conn, toothbrush)
    client.post("/hk/apply")                          # 2回目は反映されない
    assert after_first == before - 10
    assert stock_of(conn, toothbrush) == after_first
