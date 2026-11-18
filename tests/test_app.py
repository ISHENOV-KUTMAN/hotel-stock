"""在庫・発注ロジックのテスト。実行: pytest
テストは一時ファイルのDBを使うので、本物の stock.db には影響しません。
"""
from datetime import date, timedelta

import pytest

import app as hotel

TODAY = date.today()


def days(n):
    return (TODAY + timedelta(days=n)).isoformat()


def test_postgres_adapter_translates_placeholders_and_supports_both_row_access_styles():
    class FakeConnection:
        def execute(self, statement, parameters):
            self.statement = statement
            self.parameters = parameters

    raw_connection = FakeConnection()
    hotel.PostgreSQLConnection(raw_connection).execute(
        "SELECT ? AS value", (7,)
    )
    assert raw_connection.statement == "SELECT %s AS value"
    assert raw_connection.parameters == (7,)

    class Column:
        name = "value"

    class Cursor:
        description = [Column()]

    row = hotel.postgres_row(Cursor())((7,))
    assert row["value"] == 7
    assert row[0] == 7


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
    hotel.app.config["WTF_CSRF_ENABLED"] = False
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


def test_inventory_history_tracks_stock_changes(conn):
    item = make_item(conn)
    hotel.add_inventory_batch(conn, item, 20)
    hotel.consume_inventory(conn, item, 5, TODAY)
    conn.commit()

    history = conn.execute(
        "SELECT action, change_qty, stock FROM inventory_history "
        "WHERE item_id = ? ORDER BY id",
        (item,),
    ).fetchall()
    assert [(row["action"], row["change_qty"], row["stock"]) for row in history] == [
        ("received", 20, 20),
        ("used", -5, 15),
    ]


def test_inventory_history_ignores_food_items(conn):
    item = make_item(conn, name="テスト食材", category="食材")
    hotel.add_inventory_batch(conn, item, 20)
    conn.commit()
    assert conn.execute(
        "SELECT COUNT(*) FROM inventory_history WHERE item_id = ?", (item,)
    ).fetchone()[0] == 0


# ---------- 画面（ルート） ----------
def test_index_requires_login(db_path):
    res = hotel.app.test_client().get("/")
    assert res.status_code == 302 and "/login" in res.headers["Location"]
    analytics = hotel.app.test_client().get("/analytics")
    assert analytics.status_code == 302 and "/login" in analytics.headers["Location"]


def test_post_without_csrf_token_is_rejected(client, monkeypatch):
    monkeypatch.setitem(hotel.app.config, "WTF_CSRF_ENABLED", True)
    response = client.post("/hk/apply")
    assert response.status_code == 400


def test_post_forms_render_csrf_tokens(client):
    response = client.get("/")
    assert response.status_code == 200
    assert b'name="csrf_token" value="' in response.data


def test_language_switch_translates_all_main_pages(client):
    client.post("/language", data={"language": "en", "next": "/items"})

    expected = {
        "/": b"Order Suggestions",
        "/analytics": b"Analytics",
        "/items": b"Item Management",
        "/orders": b"Orders &amp; Receiving",
        "/factors": b"Factor Settings",
        "/reservations": b"Manage reservations",
        "/change-password": b"Change Password",
    }
    for path, text in expected.items():
        response = client.get(path)
        assert response.status_code == 200
        assert text in response.data
        assert b'<html lang="en">' in response.data
        assert b'class="sidebar"' in response.data
        assert b'href="/orders"' in response.data
    reservations_page = client.get("/reservations").data
    assert b"Use the following columns in the first row" in reservations_page


def test_language_switch_keeps_japanese_as_default(client):
    response = client.get("/")
    assert "発注提案".encode() in response.data


def test_account_avatar_matches_user_role(client):
    admin_page = client.get("/")
    assert b'/static/avatars/admin.png' in admin_page.data
    assert "管理者のプロフィール画像".encode() in admin_page.data

    staff_client = hotel.app.test_client()
    with staff_client.session_transaction() as session:
        session["user"], session["role"] = "staff", "staff"
    staff_page = staff_client.get("/")
    assert b'/static/avatars/staff.png' in staff_page.data
    assert "スタッフのプロフィール画像".encode() in staff_page.data

    for path in ("/static/avatars/admin.png", "/static/avatars/staff.png"):
        image = client.get(path)
        assert image.status_code == 200
        assert image.mimetype == "image/png"


def test_analytics_page_renders_inventory_and_activity_charts(client, conn):
    item = conn.execute("SELECT id FROM items LIMIT 1").fetchone()["id"]
    food_item = make_item(conn, name="テスト食材", category="食材")
    conn.execute(
        "INSERT INTO reservations (date, guests, age_group, group_type) VALUES (?,?,?,?)",
        (days(-1), 12, "30代", "個人"),
    )
    conn.execute(
        "INSERT INTO orders "
        "(item_id, item_name, qty, ordered_date, due_date, status, ordered_by, received_date) "
        "VALUES (?, 'テスト品', 8, ?, ?, 'received', 'admin', ?)",
        (item, days(-2), days(-1), days(-1)),
    )
    conn.execute(
        "INSERT INTO orders "
        "(item_id, item_name, qty, ordered_date, due_date, status, ordered_by, received_date) "
        "VALUES (?, 'テスト食材', 80, ?, ?, 'received', 'admin', ?)",
        (food_item, days(-2), days(-1), days(-1)),
    )
    conn.commit()

    response = client.get("/analytics?period=7")
    assert response.status_code == 200
    assert "日別の在庫推移".encode() in response.data
    assert "日別の予約人数".encode() in response.data
    assert "発注・入荷数量".encode() in response.data
    assert b'id="stock-chart"' in response.data
    assert b'id="reservation-chart"' in response.data
    assert b'id="order-chart"' in response.data
    assert "分析機能を有効にした日から記録".encode() in response.data
    assert "テスト食材".encode() not in response.data
    assert b"<strong>8</strong>" in response.data
    assert b"const placedValues = [0, 0, 0, 0, 8, 0, 0];" in response.data
    assert b"const receivedValues = [0, 0, 0, 0, 0, 8, 0];" in response.data


def test_login_page_loops_intro_video(client):
    response = hotel.app.test_client().get("/login")
    assert response.status_code == 200
    assert b'<video class="login-background" autoplay loop muted playsinline aria-hidden="true">' in response.data
    assert b'/static/video/intro.mp4' in response.data
    assert "在庫管理を、もっとスムーズに。".encode() not in response.data
    assert "予約と在庫をひと目で確認。必要な発注を、簡単に管理できます。".encode() not in response.data
    assert b'class="login-card"' in response.data
    assert b'color: white; text-align: left' in response.data
    assert b'background: rgba(0,0,0,.18); color: white' in response.data
    assert b'class="password-toggle"' in response.data
    assert b'<svg viewBox="0 0 24 24"' in response.data
    assert "パスワードを表示".encode() in response.data
    assert "data-hide-label=\"パスワードを隠す\"".encode() in response.data

    video = hotel.app.test_client().get("/static/video/intro.mp4")
    assert video.status_code == 200
    assert video.mimetype == "video/mp4"


def test_password_change_requires_at_least_eight_characters(client, conn):
    page = client.get("/change-password")
    assert b'minlength="8"' in page.data
    assert "8文字以上".encode() in page.data

    short_response = client.post("/change-password", data={
        "current_password": "test-admin-password",
        "new_password": "short7!",
        "confirm_password": "short7!",
    })
    assert short_response.status_code == 200
    assert "8文字以上".encode() in short_response.data

    valid_response = client.post("/change-password", data={
        "current_password": "test-admin-password",
        "new_password": "valid888",
        "confirm_password": "valid888",
    })
    assert valid_response.status_code == 302
    user = conn.execute(
        "SELECT password_hash FROM users WHERE username = 'admin'"
    ).fetchone()
    assert hotel.check_password_hash(user["password_hash"], "valid888")


def test_new_items_are_amenities_only(client, conn):
    response = client.get("/items")
    assert b'<select name="category">' not in response.data
    assert "歯ブラシ".encode() in response.data
    assert "米(kg)".encode() not in response.data

    client.post("/items/add", data={
        "name": "新しい品目",
        "category": "食材",
        "stock": "0",
        "per_guest": "1",
        "min_stock": "0",
        "lead_days": "1",
        "shelf_life_days": "",
    })
    item = conn.execute(
        "SELECT category FROM items WHERE name = ?", ("新しい品目",)
    ).fetchone()
    assert item["category"] == "アメニティ"


def test_food_items_are_hidden_from_order_page_without_deleting_them(client, conn):
    response = client.get("/")
    assert "ヨーグルト(個)".encode() not in response.data
    assert "卵(個)".encode() not in response.data
    assert "歯ブラシ".encode() in response.data

    food_count = conn.execute(
        "SELECT COUNT(*) FROM items WHERE category = '食材'"
    ).fetchone()[0]
    assert food_count > 0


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


def test_due_order_is_automatically_received_when_app_is_opened(client, conn):
    item = make_item(conn, shelf_life_days=10)
    conn.execute("UPDATE items SET lead_days = 0 WHERE id = ?", (item,))
    conn.commit()
    client.post("/order/place", data={"item_id": str(item), "qty": "25"})
    order = conn.execute("SELECT * FROM orders WHERE item_id = ?", (item,)).fetchone()
    assert order["due_date"] == TODAY.isoformat()

    client.get("/orders")
    received = conn.execute("SELECT * FROM orders WHERE id = ?", (order["id"],)).fetchone()
    assert received["status"] == "received"
    assert received["received_date"] == TODAY.isoformat()
    assert stock_of(conn, item) == 25
    assert lots(conn, item) == [(25, days(10))]

    client.get("/")
    assert stock_of(conn, item) == 25


def test_future_order_is_not_automatically_received(client, conn):
    item = make_item(conn)
    client.post("/order/place", data={"item_id": str(item), "qty": "25"})
    order = conn.execute("SELECT * FROM orders WHERE item_id = ?", (item,)).fetchone()
    assert order["due_date"] > TODAY.isoformat()

    client.get("/orders")
    assert conn.execute(
        "SELECT status FROM orders WHERE id = ?", (order["id"],)
    ).fetchone()["status"] == "ordered"
    assert stock_of(conn, item) == 0


def test_overdue_order_uses_expected_date_and_is_received_only_once(client, conn):
    item = make_item(conn, shelf_life_days=10)
    client.post("/order/place", data={"item_id": str(item), "qty": "25"})
    order = conn.execute("SELECT * FROM orders WHERE item_id = ?", (item,)).fetchone()
    due = days(-1)
    conn.execute("UPDATE orders SET due_date = ? WHERE id = ?", (due, order["id"]))
    conn.commit()

    client.get("/")
    client.get("/")
    received = conn.execute("SELECT * FROM orders WHERE id = ?", (order["id"],)).fetchone()
    assert received["status"] == "received"
    assert received["received_date"] == due
    assert stock_of(conn, item) == 25
    assert lots(conn, item) == [(25, days(9))]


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
