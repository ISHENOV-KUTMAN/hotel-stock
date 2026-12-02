import csv
import io
import math
import os
import random
import secrets
import sqlite3
import time
from datetime import date, datetime, timedelta
from functools import wraps
from threading import Thread
from urllib.parse import urlsplit

import psycopg
from flask import Flask, flash, redirect, render_template, request, session, url_for
from flask_wtf.csrf import CSRFProtect
from werkzeug.serving import is_running_from_reloader
from werkzeug.security import check_password_hash, generate_password_hash

from i18n import translate

try:  # .env があれば読み込む（なくても動く）
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

app = Flask(__name__)
# 秘密の値は、コードに書かず環境変数(.env)から読む。なければ起動ごとにランダム生成する
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE") == "1",
)
csrf = CSRFProtect(app)
DATABASE_URL = os.environ.get("DATABASE_URL")
if DATABASE_URL and DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = "postgresql://" + DATABASE_URL[len("postgres://"):]
DB = os.path.abspath(os.environ.get(
    "DATABASE_PATH",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "stock.db"),
))
PERIODS = {"1": "今日", "7": "今週", "30": "今月"}
DEMO_BOOKING_DAYS = 30
DEFAULT_ORDER_PERIOD = "30"
INTEGRITY_ERRORS = (sqlite3.IntegrityError, psycopg.IntegrityError)


class PostgreSQLConnection:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, sql, parameters=()):
        return self.connection.execute(sql.replace("?", "%s"), parameters)

    def executemany(self, sql, parameters):
        cur = self.connection.cursor()
        cur.executemany(sql.replace("?", "%s"), parameters)
        return cur

    def executescript(self, script):
        for statement in script.split(";"):
            if statement.strip():
                self.execute(statement)

    def commit(self):
        self.connection.commit()

    def close(self):
        self.connection.close()


def postgres_row(cursor):
    def make_row(values):
        columns = [column.name for column in cursor.description]
        row = dict(zip(columns, values))
        return PostgreSQLRow(row, values)

    return make_row


class PostgreSQLRow(dict):
    def __init__(self, values_by_name, values_by_index):
        super().__init__(values_by_name)
        self.values_by_index = values_by_index

    def __getitem__(self, key):
        if isinstance(key, int):
            return self.values_by_index[key]
        return super().__getitem__(key)


@app.context_processor
def inject_language():
    language = session.get("language", "ja")

    def tr(text, **values):
        translated = translate(text, language)
        if not values:
            return translated
        try:
            return translated.format(**values)
        except (IndexError, KeyError, ValueError):
            return translated

    return {"tr": tr, "language": language}


@app.route("/language", methods=["POST"])
def set_language():
    language = request.form.get("language")
    if language not in {"ja", "en"}:
        return redirect(url_for("login"))
    session["language"] = language
    next_url = request.form.get("next", "")
    parsed_next = urlsplit(next_url)
    if (parsed_next.path.startswith("/") and not parsed_next.netloc
            and not parsed_next.scheme and "\\" not in next_url):
        return redirect(next_url)
    return redirect(url_for("index") if "user" in session else url_for("login"))


def get_db():
    if DATABASE_URL:
        connection = psycopg.connect(DATABASE_URL, row_factory=postgres_row)
        return PostgreSQLConnection(connection)
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn


def initial_password(env_name, username):
    """初期ユーザーのパスワード。環境変数(.env)にあればそれを使い、なければランダムに作って表示する"""
    password = os.environ.get(env_name)
    if not password:
        password = secrets.token_urlsafe(9)
        print(f"[初期パスワード] {username}: {password}  （.env に {env_name} を書くと固定できます）")
    return password


def init_db():
    conn = get_db()
    schema = """
        CREATE TABLE IF NOT EXISTS items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            category TEXT NOT NULL,
            stock INTEGER NOT NULL DEFAULT 0,
            per_guest REAL NOT NULL DEFAULT 1,
            min_stock INTEGER NOT NULL DEFAULT 0,
            lead_days INTEGER NOT NULL DEFAULT 1,
            shelf_life_days INTEGER,
            expiry_date TEXT
        );
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS reservations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT NOT NULL,
            guests INTEGER NOT NULL,
            age_group TEXT,
            group_type TEXT
        );
        CREATE TABLE IF NOT EXISTS demo_reservation_clock (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            next_at DOUBLE PRECISION NOT NULL
        );
        CREATE TABLE IF NOT EXISTS factors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            label TEXT NOT NULL,
            factor REAL NOT NULL DEFAULT 1.0,
            UNIQUE(kind, label)
        );
        CREATE TABLE IF NOT EXISTS hk_log (
            date TEXT PRIMARY KEY,
            "user" TEXT
        );
        CREATE TABLE IF NOT EXISTS food_log (
            date TEXT PRIMARY KEY,
            "user" TEXT
        );
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            item_id INTEGER NOT NULL,
            item_name TEXT NOT NULL,
            qty INTEGER NOT NULL,
            ordered_date TEXT NOT NULL,
            due_date TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'ordered',
            ordered_by TEXT,
            received_date TEXT
        );
        CREATE TABLE IF NOT EXISTS inventory_batches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            item_id INTEGER NOT NULL,
            qty INTEGER NOT NULL DEFAULT 0,
            received_date TEXT,
            expiry_date TEXT
        );
        CREATE TABLE IF NOT EXISTS inventory_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            item_id INTEGER NOT NULL,
            item_name TEXT NOT NULL,
            event_date TEXT NOT NULL,
            stock INTEGER NOT NULL,
            change_qty INTEGER NOT NULL DEFAULT 0,
            action TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_inventory_history_item_date
            ON inventory_history (item_id, event_date, id);
        CREATE TABLE IF NOT EXISTS app_migrations (
            name TEXT PRIMARY KEY
        );
    """
    if DATABASE_URL:
        schema = schema.replace(
            "INTEGER PRIMARY KEY AUTOINCREMENT", "SERIAL PRIMARY KEY"
        )
    conn.executescript(schema)
    if DATABASE_URL:
        column_rows = conn.execute(
            "SELECT column_name AS name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = 'items'"
        )
    else:
        column_rows = conn.execute("PRAGMA table_info(items)")
    item_columns = {row["name"] for row in column_rows}
    if "shelf_life_days" not in item_columns:
        conn.execute("ALTER TABLE items ADD COLUMN shelf_life_days INTEGER")
    if conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0:
        soon = (date.today() + timedelta(days=5)).isoformat()
        conn.executemany(
            "INSERT INTO items (name, category, stock, per_guest, min_stock, lead_days, expiry_date) "
            "VALUES (?,?,?,?,?,?,?)",
            [
                ("くし", "アメニティ", 100, 1, 20, 3, None),
                ("歯ブラシ", "アメニティ", 100, 1, 20, 3, None),
                ("シャンプー", "アメニティ", 100, 1, 20, 3, None),
                ("コンディショナー", "アメニティ", 100, 1, 20, 3, None),
                ("ボディーソープ", "アメニティ", 100, 1, 20, 3, None),
                ("コーヒー(パック)", "アメニティ", 100, 1, 20, 2, None),
                ("紅茶(パック)", "アメニティ", 100, 1, 20, 2, None),
                ("剃刀", "アメニティ", 100, 1, 20, 3, None),
                ("米(kg)", "食材", 30, 0.15, 5, 2, None),
                ("卵(個)", "食材", 120, 0.5, 30, 2, None),
                ("納豆(パック)", "食材", 100, 0.5, 20, 2, None),
                ("味噌汁(食)", "食材", 100, 1, 20, 2, None),
                ("ヨーグルト(個)", "食材", 100, 0.7, 20, 2, None),
            ],
        )
    if not conn.execute(
        "SELECT 1 FROM app_migrations WHERE name = 'inventory_batches_v1'"
    ).fetchone():
        conn.execute(
            "INSERT INTO inventory_batches (item_id, qty, received_date, expiry_date) "
            "SELECT id, stock, NULL, expiry_date FROM items WHERE stock > 0"
        )
        conn.execute(
            "INSERT INTO app_migrations (name) VALUES ('inventory_batches_v1')"
        )
    if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
        conn.executemany(
            "INSERT INTO users (username, password_hash, role) VALUES (?,?,?)",
            [
                ("admin", generate_password_hash(initial_password("ADMIN_PASSWORD", "admin")), "admin"),
                ("staff", generate_password_hash(initial_password("STAFF_PASSWORD", "staff")), "staff"),
            ],
        )
    if conn.execute("SELECT COUNT(*) FROM factors").fetchone()[0] == 0:
        # サンプル値。係数設定ページで変更できる
        conn.executemany(
            "INSERT INTO factors (kind, label, factor) VALUES (?,?,?)",
            [
                ("group_type", "団体", 1.2), ("group_type", "個人", 1.0),
                ("age_group", "20代", 1.1), ("age_group", "30代", 1.0),
                ("age_group", "40代", 1.0), ("age_group", "50代", 0.9),
                ("age_group", "60代", 0.8),
            ],
        )
    ensure_inventory_batches(conn)
    if not conn.execute(
        "SELECT 1 FROM app_migrations WHERE name = 'inventory_history_v1'"
    ).fetchone():
        today = date.today().isoformat()
        conn.execute(
            "INSERT INTO inventory_history "
            "(item_id, item_name, event_date, stock, change_qty, action) "
            "SELECT id, name, ?, stock, 0, 'opening' FROM items WHERE category = 'アメニティ'",
            (today,),
        )
        conn.execute(
            "INSERT INTO app_migrations (name) VALUES ('inventory_history_v1')"
        )
    conn.commit()
    conn.close()


def record_inventory_history(conn, item_id, action, change_qty, event_date=None):
    item = conn.execute(
        "SELECT name, category, stock FROM items WHERE id = ?", (item_id,)
    ).fetchone()
    if item and item["category"] == "アメニティ":
        conn.execute(
            "INSERT INTO inventory_history "
            "(item_id, item_name, event_date, stock, change_qty, action) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (item_id, item["name"], event_date or date.today().isoformat(),
             item["stock"], change_qty, action),
        )


def sync_item_stock(conn, item_id):
    batches = conn.execute(
        "SELECT COALESCE(SUM(qty), 0) AS stock, MIN(expiry_date) AS expiry_date "
        "FROM inventory_batches WHERE item_id = ? AND qty > 0",
        (item_id,),
    ).fetchone()
    conn.execute(
        "UPDATE items SET stock = ?, expiry_date = ? WHERE id = ?",
        (batches["stock"], batches["expiry_date"], item_id),
    )


def ensure_inventory_batches(conn):
    """在庫(stock)があるのにロットが1つもない品目(スクリプトで追加した品目など)を、
    1つのロットとして登録する。これがないと、在庫が0に書き換えられてしまう。"""
    rows = conn.execute(
        "SELECT id, stock, expiry_date FROM items WHERE stock > 0 "
        "AND id NOT IN (SELECT item_id FROM inventory_batches WHERE qty > 0)"
    ).fetchall()
    for r in rows:
        conn.execute(
            "INSERT INTO inventory_batches (item_id, qty, received_date, expiry_date) "
            "VALUES (?, ?, ?, ?)",
            (r["id"], r["stock"], date.today().isoformat(), r["expiry_date"]),
        )


def add_inventory_batch(conn, item_id, qty, expiry_date=None, received_date=None):
    if qty <= 0:
        return
    received_date = received_date or date.today().isoformat()
    if expiry_date is None:
        item = conn.execute(
            "SELECT shelf_life_days FROM items WHERE id = ?", (item_id,)
        ).fetchone()
        if item and item["shelf_life_days"] is not None:
            expiry_date = (
                date.fromisoformat(received_date)
                + timedelta(days=item["shelf_life_days"])
            ).isoformat()
    same = conn.execute(
        "SELECT id FROM inventory_batches WHERE item_id = ? AND qty > 0 "
        "AND COALESCE(expiry_date, '') = COALESCE(?, '')",
        (item_id, expiry_date),
    ).fetchone()
    if same:   # 同じ期限のロットがあれば合算する
        conn.execute("UPDATE inventory_batches SET qty = qty + ? WHERE id = ?", (qty, same["id"]))
    else:
        conn.execute(
            "INSERT INTO inventory_batches (item_id, qty, received_date, expiry_date) "
            "VALUES (?, ?, ?, ?)",
            (item_id, qty, received_date, expiry_date),
        )
    sync_item_stock(conn, item_id)
    record_inventory_history(conn, item_id, "received", qty)


def receive_due_orders(conn, today):
    """Automatically receive outstanding orders on or after their expected date."""
    orders = conn.execute(
        "SELECT * FROM orders WHERE status = 'ordered' AND due_date <= ? "
        "ORDER BY due_date, id",
        (today.isoformat(),),
    ).fetchall()
    received = []
    for order in orders:
        cursor = conn.execute(
            "UPDATE orders SET status = 'received', received_date = ? "
            "WHERE id = ? AND status = 'ordered'",
            (order["due_date"], order["id"]),
        )
        if cursor.rowcount:
            add_inventory_batch(
                conn, order["item_id"], order["qty"],
                received_date=order["due_date"],
            )
            received.append(order)
    if received:
        conn.commit()
    return received


@app.before_request
def auto_receive_due_orders():
    if "user" not in session:
        return
    conn = get_db()
    try:
        received = receive_due_orders(conn, date.today())
    finally:
        conn.close()
    if received:
        message = translate(
            "入荷予定日になった発注{count}件を自動で入荷済みにし、在庫に反映しました",
            session.get("language", "ja"),
        )
        flash(message.format(count=len(received)))


def consume_inventory(conn, item_id, qty, today, action="used"):
    remaining = qty
    batches = conn.execute(
        "SELECT id, qty FROM inventory_batches "
        "WHERE item_id = ? AND qty > 0 AND (expiry_date IS NULL OR expiry_date >= ?) "
        "ORDER BY CASE WHEN expiry_date IS NULL THEN 1 ELSE 0 END, "
        "expiry_date, received_date, id",
        (item_id, today.isoformat()),
    ).fetchall()
    for batch in batches:
        used = min(remaining, batch["qty"])
        if used:
            conn.execute(
                "UPDATE inventory_batches SET qty = qty - ? WHERE id = ?",
                (used, batch["id"]),
            )
            remaining -= used
        if remaining == 0:
            break
    sync_item_stock(conn, item_id)
    used = qty - remaining
    if used:
        record_inventory_history(conn, item_id, action, -used)
    return used


# ---------- ログイン / ロール ----------
def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if "user" not in session:
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return wrapper


def admin_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if "user" not in session:
            return redirect(url_for("login"))
        if session.get("role") != "admin":
            flash("管理者のみ使用できます")
            return redirect(url_for("index"))
        return f(*args, **kwargs)
    return wrapper


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        conn = get_db()
        user = conn.execute(
            "SELECT * FROM users WHERE username = ?", (request.form["username"],)
        ).fetchone()
        conn.close()
        if user and check_password_hash(user["password_hash"], request.form["password"]):
            session["user"] = user["username"]
            session["role"] = user["role"]
            return redirect(url_for("index"))
        flash("ユーザー名またはパスワードが違います")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/change-password", methods=["GET", "POST"])
@login_required
def change_password():
    if request.method == "POST":
        current_password = request.form.get("current_password", "")
        new_password = request.form.get("new_password", "")
        confirm_password = request.form.get("confirm_password", "")

        conn = get_db()
        user = conn.execute(
            "SELECT password_hash FROM users WHERE username = ?", (session["user"],)
        ).fetchone()
        if not user or not check_password_hash(user["password_hash"], current_password):
            conn.close()
            flash("現在のパスワードが違います")
            return render_template("change_password.html")
        if len(new_password) < 8:
            conn.close()
            flash("新しいパスワードは8文字以上にしてください")
            return render_template("change_password.html")
        if check_password_hash(user["password_hash"], new_password):
            conn.close()
            flash("現在と異なるパスワードを設定してください")
            return render_template("change_password.html")
        if new_password != confirm_password:
            conn.close()
            flash("新しいパスワードが一致しません")
            return render_template("change_password.html")

        conn.execute(
            "UPDATE users SET password_hash = ? WHERE username = ?",
            (generate_password_hash(new_password), session["user"]),
        )
        conn.commit()
        conn.close()
        flash("パスワードを変更しました")
        return redirect(url_for("index"))

    return render_template("change_password.html")


# ---------- 計算ロジック ----------
def get_factors(conn):
    return {(r["kind"], r["label"]): r["factor"] for r in conn.execute("SELECT * FROM factors")}


def effective_guests(conn, start, end):
    """日付 -> 係数を掛けた「有効人数」。年代と団体/個人の係数を反映する。"""
    f = get_factors(conn)
    result = {}
    cur = start
    while cur <= end:
        result[cur.isoformat()] = 0.0
        cur += timedelta(days=1)
    rows = conn.execute(
        "SELECT date, guests, age_group, group_type FROM reservations WHERE date BETWEEN ? AND ?",
        (start.isoformat(), end.isoformat()),
    )
    for r in rows:
        k = f.get(("group_type", r["group_type"]), 1.0) * f.get(("age_group", r["age_group"]), 1.0)
        result[r["date"]] += r["guests"] * k
    return result


def hk_done(conn, d):
    return conn.execute("SELECT 1 FROM hk_log WHERE date = ?", (d.isoformat(),)).fetchone() is not None


def food_done(conn, d):
    return conn.execute("SELECT 1 FROM food_log WHERE date = ?", (d.isoformat(),)).fetchone() is not None


def item_start(item, today, hk, food):
    # 反映済みなら、その種類(アメニティ/食材)の本日分はすでに在庫から引かれている
    done = hk if item["category"] == "アメニティ" else food
    if done:
        return today + timedelta(days=1)
    return today


# ---------- 発注提案 ----------
@app.route("/")
@login_required
def index():
    period = request.args.get("period", DEFAULT_ORDER_PERIOD)
    if period not in PERIODS:
        period = DEFAULT_ORDER_PERIOD
    days = int(period)
    today = date.today()
    language = session.get("language", "ja")
    periods = {key: translate(value, language) for key, value in PERIODS.items()}

    conn = get_db()
    ensure_inventory_batches(conn)
    hk = hk_done(conn, today)
    food = food_done(conn, today)
    items = conn.execute(
        "SELECT * FROM items WHERE category = 'アメニティ' ORDER BY name"
    ).fetchall()
    planning_days = max([days, *(it["lead_days"] + 1 for it in items)])
    # After HK or food usage is applied, the calculation starts tomorrow.
    eff = effective_guests(conn, today, today + timedelta(days=planning_days))
    inventory_lots = []
    for batch in conn.execute(
        "SELECT b.id, b.item_id, b.qty, b.received_date, b.expiry_date, "
        "i.name, i.category FROM inventory_batches b "
        "JOIN items i ON i.id = b.item_id "
        "WHERE b.qty > 0 AND i.category = 'アメニティ' "
        "ORDER BY i.name, "
        "CASE WHEN b.expiry_date IS NULL THEN 1 ELSE 0 END, "
        "b.expiry_date, b.received_date, b.id"
    ):
        days_left = (
            (date.fromisoformat(batch["expiry_date"]) - today).days
            if batch["expiry_date"] else None
        )
        exp_class = "expired" if days_left is not None and days_left < 0 else (
            "soon" if days_left is not None and days_left <= 2 else ""
        )
        inventory_lots.append({
            **dict(batch), "days_left": days_left, "exp_class": exp_class,
        })

    # 発注済み(未入荷)の集計: 品目ごとの合計数・最短の入荷予定日・入荷予定の一覧
    pending, arrivals = {}, {}
    for o in conn.execute("SELECT item_id, qty, due_date FROM orders WHERE status = 'ordered'"):
        p = pending.setdefault(o["item_id"], {"qty": 0, "due": o["due_date"]})
        p["qty"] += o["qty"]
        p["due"] = min(p["due"], o["due_date"])
        arrivals.setdefault(o["item_id"], []).append((o["due_date"], o["qty"]))

    dates = [today + timedelta(days=i) for i in range(days)]
    rows, forecast = [], []
    for it in items:
        usable_stock = conn.execute(
            "SELECT COALESCE(SUM(qty), 0) FROM inventory_batches "
            "WHERE item_id = ? AND qty > 0 AND (expiry_date IS NULL OR expiry_date >= ?)",
            (it["id"], today.isoformat()),
        ).fetchone()[0]
        start = item_start(it, today, hk, food)
        horizon = max(days, it["lead_days"] + 1)
        total = sum(eff.get((start + timedelta(days=i)).isoformat(), 0) for i in range(horizon))
        need = math.ceil(it["per_guest"] * total)
        pend = pending.get(it["id"], {"qty": 0, "due": None})
        # 発注済みの分は不足から差し引く(二重発注を防ぐ)
        order = max(need + it["min_stock"] - usable_stock - pend["qty"], 0)

        days_left, exp_class = None, ""
        if it["expiry_date"]:
            days_left = (date.fromisoformat(it["expiry_date"]) - today).days
            if days_left < 0:
                exp_class = "expired"
            elif days_left <= 2:
                exp_class = "soon"

        rows.append({**dict(it), "need": need, "order": order,
                     "low": usable_stock < it["min_stock"],
                     "days_left": days_left, "exp_class": exp_class,
                     "pending": pend["qty"], "usable_stock": usable_stock,
                     "next_due": pend["due"][5:].replace("-", "/") if pend["due"] else ""})

        remaining, cells = float(usable_stock), []
        for i, d in enumerate(dates):
            if d >= start:
                remaining -= it["per_guest"] * eff.get(d.isoformat(), 0)
            # 入荷予定の発注分を加算(予定日を過ぎた未入荷分は初日に加算)
            for due, qty in arrivals.get(it["id"], []):
                if due == d.isoformat() or (i == 0 and due < d.isoformat()):
                    remaining += qty
            cells.append({"value": round(remaining),
                          "low": remaining < it["min_stock"], "neg": remaining < 0})
        forecast.append({"name": it["name"], "cells": cells})

    period_end = dates[-1].isoformat()
    reservation_summary = conn.execute(
        "SELECT COUNT(*) AS bookings, COALESCE(SUM(guests), 0) AS guests "
        "FROM reservations WHERE date BETWEEN ? AND ?",
        (today.isoformat(), period_end),
    ).fetchone()
    by_type = conn.execute(
        "SELECT COALESCE(NULLIF(group_type, ''), '不明') AS label, SUM(guests) AS n "
        "FROM reservations WHERE date BETWEEN ? AND ? GROUP BY label",
        (today.isoformat(), period_end),
    ).fetchall()
    by_age = conn.execute(
        "SELECT COALESCE(NULLIF(age_group, ''), '不明') AS label, SUM(guests) AS n "
        "FROM reservations WHERE date BETWEEN ? AND ? GROUP BY label",
        (today.isoformat(), period_end),
    ).fetchall()
    today_guests = conn.execute(
        "SELECT COALESCE(SUM(guests), 0) FROM reservations WHERE date = ?",
        (today.isoformat(),),
    ).fetchone()[0]
    conn.close()

    return render_template(
        "index.html", rows=rows, forecast=forecast, dates=dates,
        inventory_lots=inventory_lots, today=today,
        today_guests=today_guests, by_type=by_type, by_age=by_age,
        reservation_summary=reservation_summary, period_days=days,
        period=period, periods=periods, period_label=periods[period], hk=hk, food=food,
    )


@app.route("/update", methods=["POST"])
@login_required
def update():
    try:
        change = int(request.form["change"])
        expiry = request.form.get("expiry") or None
        if expiry:
            date.fromisoformat(expiry)
    except (ValueError, KeyError):
        flash("数字や日付の入力が正しくありません")
        return redirect(url_for("index"))
    conn = get_db()
    ensure_inventory_batches(conn)
    item = conn.execute("SELECT id FROM items WHERE id = ?", (request.form.get("id"),)).fetchone()
    if not item:
        conn.close()
        flash("品目が見つかりません")
        return redirect(url_for("index"))
    consumed = 0
    if change > 0:
        add_inventory_batch(conn, item["id"], change, expiry)   # 期限つきの入荷ロット
    elif change < 0:
        consumed = consume_inventory(conn, item["id"], -change, date.today())
    conn.commit()
    conn.close()
    if change > 0:
        msg = f"在庫を{change}個追加しました（新しいロットとして登録）"
        flash(msg + (f"　期限: {expiry}" if expiry else ""))
    elif change < 0:
        flash(f"在庫を{consumed}個減らしました（期限の近いロットから使用）")
    elif expiry:
        flash("期限は、入荷（＋）の数と一緒に入力してください")
    return redirect(url_for("index"))


@app.route("/batches/<int:bid>/discard", methods=["POST"])
@login_required
def discard_batch(bid):
    """期限切れなどで使えないロットを、在庫から外す(廃棄)"""
    conn = get_db()
    b = conn.execute("SELECT * FROM inventory_batches WHERE id = ?", (bid,)).fetchone()
    if b:
        conn.execute("DELETE FROM inventory_batches WHERE id = ?", (bid,))
        sync_item_stock(conn, b["item_id"])
        record_inventory_history(conn, b["item_id"], "discarded", -b["qty"])
        conn.commit()
        flash(f"{b['qty']}個を廃棄として在庫から外しました")
    conn.close()
    return redirect(url_for("index"))


# ---------- 発注 ----------
@app.route("/order/place", methods=["POST"])
@login_required
def place_order():
    """1品目の発注にも「まとめて発注」にも使う。item_id と qty を同じ順番で受け取る。"""
    ids = request.form.getlist("item_id")
    qtys = request.form.getlist("qty")
    period = request.form.get("period", "1")
    today = date.today()

    conn = get_db()
    placed = []
    for iid, q in zip(ids, qtys):
        try:
            iid, q = int(iid), int(q)
        except ValueError:
            continue
        if q <= 0:
            continue
        it = conn.execute("SELECT * FROM items WHERE id = ?", (iid,)).fetchone()
        if not it:
            continue
        due = (today + timedelta(days=it["lead_days"])).isoformat()
        conn.execute(
            "INSERT INTO orders (item_id, item_name, qty, ordered_date, due_date, status, ordered_by) "
            "VALUES (?,?,?,?,?,'ordered',?)",
            (it["id"], it["name"], q, today.isoformat(), due, session["user"]),
        )
        placed.append(f'{it["name"]} {q}個')
    conn.commit()
    conn.close()

    if placed:
        flash("発注しました: " + "、".join(placed))
    else:
        flash("発注する数量を入力してください")
    return redirect(url_for("index", period=period))


@app.route("/orders")
@login_required
def orders_page():
    conn = get_db()
    pending = conn.execute(
        "SELECT * FROM orders WHERE status = 'ordered' ORDER BY due_date, id"
    ).fetchall()
    done = conn.execute(
        "SELECT * FROM orders WHERE status != 'ordered' ORDER BY id DESC LIMIT 30"
    ).fetchall()
    conn.close()
    return render_template("orders.html", pending=pending, done=done,
                           today=date.today().isoformat())


@app.route("/analytics")
@login_required
def analytics_page():
    today = date.today()
    period = request.args.get("period", "30")
    if period not in {"7", "30", "90"}:
        period = "30"
    days = int(period)
    start = today - timedelta(days=days - 1)
    start_text, today_text = start.isoformat(), today.isoformat()

    conn = get_db()
    items = conn.execute(
        "SELECT id, name, category, stock, min_stock FROM items "
        "WHERE category = 'アメニティ' ORDER BY name"
    ).fetchall()
    item_id = request.args.get("item_id", type=int)
    item_ids = {item["id"] for item in items}
    if item_id not in item_ids:
        item_id = items[0]["id"] if items else None
    selected_item = next((item for item in items if item["id"] == item_id), None)

    reservations = {
        row["date"]: row["guests"]
        for row in conn.execute(
            "SELECT date, SUM(guests) AS guests FROM reservations "
            "WHERE date BETWEEN ? AND ? GROUP BY date",
            (start_text, today_text),
        )
    }
    orders = {}
    for row in conn.execute(
        "SELECT o.ordered_date AS date, SUM(o.qty) AS qty FROM orders o "
        "JOIN items i ON i.id = o.item_id "
        "WHERE i.category = 'アメニティ' AND o.status != 'cancelled' "
        "AND o.ordered_date BETWEEN ? AND ? GROUP BY o.ordered_date",
        (start_text, today_text),
    ):
        orders.setdefault(row["date"], {"placed": 0, "received": 0})["placed"] = row["qty"]
    for row in conn.execute(
        "SELECT o.received_date AS date, SUM(o.qty) AS qty FROM orders o "
        "JOIN items i ON i.id = o.item_id "
        "WHERE i.category = 'アメニティ' AND o.status = 'received' "
        "AND o.received_date BETWEEN ? AND ? GROUP BY o.received_date",
        (start_text, today_text),
    ):
        orders.setdefault(row["date"], {"placed": 0, "received": 0})["received"] = row["qty"]

    stock_history = []
    if item_id is not None:
        baseline = conn.execute(
            "SELECT stock FROM inventory_history WHERE item_id = ? AND event_date < ? "
            "AND item_id IN (SELECT id FROM items WHERE category = 'アメニティ') "
            "ORDER BY event_date DESC, id DESC LIMIT 1",
            (item_id, start_text),
        ).fetchone()
        history_rows = conn.execute(
            "SELECT event_date, stock FROM inventory_history "
            "WHERE item_id = ? AND event_date BETWEEN ? AND ? "
            "AND item_id IN (SELECT id FROM items WHERE category = 'アメニティ') "
            "ORDER BY event_date, id",
            (item_id, start_text, today_text),
        ).fetchall()
        daily_stock = {row["event_date"]: row["stock"] for row in history_rows}
        last_stock = baseline["stock"] if baseline else None
        current = start
        while current <= today:
            day = current.isoformat()
            if day in daily_stock:
                last_stock = daily_stock[day]
            stock_history.append({
                "label": current.strftime("%m/%d"),
                "value": last_stock,
            })
            current += timedelta(days=1)

    date_labels = []
    reservation_values = []
    placed_values = []
    received_values = []
    current = start
    while current <= today:
        day = current.isoformat()
        date_labels.append(current.strftime("%m/%d"))
        reservation_values.append(reservations.get(day, 0))
        order_data = orders.get(day, {"placed": 0, "received": 0})
        placed_values.append(order_data["placed"])
        received_values.append(order_data["received"])
        current += timedelta(days=1)

    upcoming_end = (today + timedelta(days=6)).isoformat()
    upcoming_guests = conn.execute(
        "SELECT COALESCE(SUM(guests), 0) FROM reservations WHERE date BETWEEN ? AND ?",
        (today_text, upcoming_end),
    ).fetchone()[0]
    received_qty = conn.execute(
        "SELECT COALESCE(SUM(o.qty), 0) FROM orders o "
        "JOIN items i ON i.id = o.item_id "
        "WHERE i.category = 'アメニティ' AND o.status = 'received' "
        "AND o.received_date BETWEEN ? AND ?",
        (start_text, today_text),
    ).fetchone()[0]
    conn.close()

    max_stock = max((item["stock"] for item in items), default=0) or 1
    return render_template(
        "analytics.html", items=items, selected_item=selected_item, period=period,
        date_labels=date_labels, reservation_values=reservation_values,
        placed_values=placed_values, received_values=received_values,
        stock_history=stock_history, upcoming_guests=upcoming_guests,
        received_qty=received_qty, max_stock=max_stock,
        history_start=start_text,
    )


@app.route("/orders/<int:oid>/receive", methods=["POST"])
@login_required
def receive_order(oid):
    expiry = request.form.get("expiry") or None
    try:
        if expiry:
            date.fromisoformat(expiry)
    except ValueError:
        flash("期限の日付が正しくありません")
        return redirect(url_for("orders_page"))
    conn = get_db()
    o = conn.execute("SELECT * FROM orders WHERE id = ? AND status = 'ordered'", (oid,)).fetchone()
    if o:
        add_inventory_batch(conn, o["item_id"], o["qty"], expiry)   # 新しいロット(期限つき)
        conn.execute("UPDATE orders SET status = 'received', received_date = ? WHERE id = ?",
                     (date.today().isoformat(), oid))
        conn.commit()
        flash(f'{o["item_name"]} {o["qty"]}個を入荷として在庫に反映しました')
    else:
        flash("この発注はすでに処理済みです")
    conn.close()
    return redirect(url_for("orders_page"))


@app.route("/orders/<int:oid>/cancel", methods=["POST"])
@admin_required
def cancel_order(oid):
    conn = get_db()
    conn.execute("UPDATE orders SET status = 'cancelled' WHERE id = ? AND status = 'ordered'", (oid,))
    conn.commit()
    conn.close()
    flash("発注を取り消しました")
    return redirect(url_for("orders_page"))


# ---------- 朝のHK反映 ----------
@app.route("/hk/apply", methods=["POST"])
@login_required
def apply_hk():
    today = date.today()
    conn = get_db()
    if hk_done(conn, today):
        flash("本日分はすでに反映済みです")
    else:
        ensure_inventory_batches(conn)
        total = effective_guests(conn, today, today).get(today.isoformat(), 0)
        amenities = conn.execute("SELECT * FROM items WHERE category = 'アメニティ'").fetchall()
        for it in amenities:
            used = math.ceil(it["per_guest"] * total)
            consume_inventory(conn, it["id"], used, today, action="housekeeping")
        conn.execute(
            'INSERT INTO hk_log (date, "user") VALUES (?, ?)',
            (today.isoformat(), session["user"]),
        )
        conn.commit()
        flash(f"アメニティ{len(amenities)}品目の本日分の消費を反映しました")
    conn.close()
    return redirect(url_for("index"))


@app.route("/hk/reset", methods=["POST"])
@admin_required
def reset_hk():
    # デモ・テスト用。反映済みフラグを外すだけで、在庫は元に戻らない
    conn = get_db()
    conn.execute("DELETE FROM hk_log WHERE date = ?", (date.today().isoformat(),))
    conn.commit()
    conn.close()
    flash("本日の反映済みフラグを解除しました（在庫は戻りません）")
    return redirect(url_for("index"))


# ---------- 食材の消費反映(営業終了後) ----------
@app.route("/food/apply", methods=["POST"])
@login_required
def apply_food():
    today = date.today()
    conn = get_db()
    if food_done(conn, today):
        flash("本日の食材分はすでに反映済みです")
    else:
        ensure_inventory_batches(conn)
        total = effective_guests(conn, today, today).get(today.isoformat(), 0)
        foods = conn.execute("SELECT * FROM items WHERE category = '食材'").fetchall()
        for it in foods:
            used = math.ceil(it["per_guest"] * total)
            consume_inventory(conn, it["id"], used, today, action="food")
        conn.execute(
            'INSERT INTO food_log (date, "user") VALUES (?, ?)',
            (today.isoformat(), session["user"]),
        )
        conn.commit()
        flash(f"食材{len(foods)}品目の本日分の消費を反映しました")
    conn.close()
    return redirect(url_for("index"))


@app.route("/food/reset", methods=["POST"])
@admin_required
def reset_food():
    # デモ・テスト用。反映済みフラグを外すだけで、在庫は元に戻らない
    conn = get_db()
    conn.execute("DELETE FROM food_log WHERE date = ?", (date.today().isoformat(),))
    conn.commit()
    conn.close()
    flash("本日の食材の反映済みフラグを解除しました（在庫は戻りません）")
    return redirect(url_for("index"))


# ---------- 品目管理(管理者) ----------
@app.route("/items")
@admin_required
def items_page():
    conn = get_db()
    items = conn.execute(
        "SELECT * FROM items WHERE category = 'アメニティ' ORDER BY name"
    ).fetchall()
    conn.close()
    return render_template("items.html", items=items)


@app.route("/items/add", methods=["POST"])
@admin_required
def add_item():
    try:
        name = request.form["name"].strip()
        stock = int(request.form["stock"])
        per_guest = float(request.form["per_guest"])
        min_stock = int(request.form["min_stock"])
        lead_days = int(request.form["lead_days"])
        shelf_life_days = request.form.get("shelf_life_days", "").strip()
        shelf_life_days = int(shelf_life_days) if shelf_life_days else None
        expiry = request.form.get("expiry") or None
        if (not name or stock < 0 or per_guest < 0 or min_stock < 0
                or lead_days < 0
                or (shelf_life_days is not None and shelf_life_days < 1)):
            raise ValueError
        if expiry:
            date.fromisoformat(expiry)
        conn = get_db()
        insert_sql = (
            "INSERT INTO items (name, category, stock, per_guest, min_stock, lead_days, "
            "shelf_life_days, expiry_date) VALUES (?,?,?,?,?,?,?,?)"
        )
        if DATABASE_URL:
            insert_sql += " RETURNING id"
        cursor = conn.execute(
            insert_sql,
            (name, "アメニティ", stock, per_guest, min_stock, lead_days,
             shelf_life_days, expiry),
        )
        item_id = cursor.fetchone()["id"] if DATABASE_URL else cursor.lastrowid
        if stock:
            add_inventory_batch(conn, item_id, stock, expiry)
        else:
            record_inventory_history(conn, item_id, "opening", 0)
        conn.commit()
        conn.close()
        flash("品目を追加しました")
    except ValueError:
        flash("数値の入力が正しくありません")
    return redirect(url_for("items_page"))


@app.route("/items/<int:item_id>/edit", methods=["POST"])
@admin_required
def edit_item(item_id):
    try:
        shelf_life_days = request.form.get("shelf_life_days", "").strip()
        shelf_life_days = int(shelf_life_days) if shelf_life_days else None
        if shelf_life_days is not None and shelf_life_days < 1:
            raise ValueError
        conn = get_db()
        conn.execute(
            "UPDATE items SET per_guest = ?, min_stock = ?, lead_days = ?, "
            "shelf_life_days = ? WHERE id = ?",
            (float(request.form["per_guest"]), int(request.form["min_stock"]),
             int(request.form["lead_days"]), shelf_life_days, item_id),
        )
        conn.commit()
        conn.close()
        flash("更新しました")
    except ValueError:
        flash("数値の入力が正しくありません")
    return redirect(url_for("items_page"))


@app.route("/items/<int:item_id>/delete", methods=["POST"])
@admin_required
def delete_item(item_id):
    conn = get_db()
    item = conn.execute("SELECT stock FROM items WHERE id = ?", (item_id,)).fetchone()
    if item:
        record_inventory_history(conn, item_id, "deleted", -item["stock"])
    conn.execute("DELETE FROM inventory_batches WHERE item_id = ?", (item_id,))
    conn.execute("DELETE FROM items WHERE id = ?", (item_id,))
    conn.commit()
    conn.close()
    flash("削除しました")
    return redirect(url_for("items_page"))


# ---------- 係数設定(管理者) ----------
@app.route("/factors")
@admin_required
def factors_page():
    conn = get_db()
    rows = conn.execute("SELECT * FROM factors ORDER BY kind, label").fetchall()
    conn.close()
    return render_template("factors.html", rows=rows)


@app.route("/factors/add", methods=["POST"])
@admin_required
def add_factor():
    try:
        conn = get_db()
        conn.execute(
            "INSERT INTO factors (kind, label, factor) VALUES (?,?,?)",
            (request.form["kind"], request.form["label"].strip(), float(request.form["factor"])),
        )
        conn.commit()
        conn.close()
        flash("係数を追加しました")
    except ValueError:
        flash("係数は数字で入力してください")
    except INTEGRITY_ERRORS:
        flash("同じ名前の係数がすでにあります")
    return redirect(url_for("factors_page"))


@app.route("/factors/<int:fid>/edit", methods=["POST"])
@admin_required
def edit_factor(fid):
    try:
        conn = get_db()
        conn.execute("UPDATE factors SET factor = ? WHERE id = ?", (float(request.form["factor"]), fid))
        conn.commit()
        conn.close()
        flash("更新しました")
    except ValueError:
        flash("係数は数字で入力してください")
    return redirect(url_for("factors_page"))


@app.route("/factors/<int:fid>/delete", methods=["POST"])
@admin_required
def delete_factor(fid):
    conn = get_db()
    conn.execute("DELETE FROM factors WHERE id = ?", (fid,))
    conn.commit()
    conn.close()
    flash("削除しました")
    return redirect(url_for("factors_page"))


# ---------- 予約(管理者) ----------
def parse_date(s):
    s = s.strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            pass
    raise ValueError(f"日付の形式が正しくありません: {s}")


def add_demo_reservation_if_due(conn, now, today):
    # Claim the interval and insert the reservation in the same transaction.
    claimed = conn.execute(
        "INSERT INTO demo_reservation_clock (id, next_at) VALUES (1, ?) "
        "ON CONFLICT (id) DO UPDATE SET next_at = excluded.next_at "
        "WHERE demo_reservation_clock.next_at <= ?",
        (now + 60, now),
    )
    if not claimed.rowcount:
        conn.commit()
        return False

    booking_date = today + timedelta(days=random.randrange(DEMO_BOOKING_DAYS))
    group = random.random() < 0.2
    guests = random.randint(8, 20) if group else random.randint(1, 4)
    conn.execute(
        "INSERT INTO reservations (date, guests, age_group, group_type) VALUES (?,?,?,?)",
        (booking_date.isoformat(), guests, random.choice(("20代", "30代", "40代")),
         "団体" if group else "個人"),
    )
    conn.commit()
    return True


def run_demo_reservation_simulator():
    while True:
        conn = None
        try:
            conn = get_db()
            add_demo_reservation_if_due(conn, time.time(), date.today())
        except (sqlite3.Error, psycopg.Error):
            app.logger.exception("Demo reservation could not be saved")
        finally:
            if conn is not None:
                conn.close()
        time.sleep(5)


@app.cli.command("demo-reservations")
def demo_reservations_worker():
    init_db()
    run_demo_reservation_simulator()


@app.route("/reservations")
@admin_required
def reservations():
    conn = get_db()
    today = date.today().isoformat()
    rows = conn.execute(
        "SELECT *, COUNT(*) OVER () AS total_reservations FROM reservations "
        "WHERE date >= ? ORDER BY date, id DESC LIMIT 200",
        (today,),
    ).fetchall()
    total_reservations = rows[0]["total_reservations"] if rows else 0
    age_groups = [r["label"] for r in conn.execute(
        "SELECT label FROM factors WHERE kind = 'age_group' ORDER BY label")]
    group_types = [r["label"] for r in conn.execute(
        "SELECT label FROM factors WHERE kind = 'group_type' ORDER BY label")]
    conn.close()
    return render_template(
        "reservations.html", rows=rows, age_groups=age_groups,
        group_types=group_types, today=today, total_reservations=total_reservations,
        demo_live=os.environ.get("DEMO_RESERVATIONS") == "1",
    )


@app.route("/reservations/add", methods=["POST"])
@admin_required
def add_reservation():
    try:
        d = parse_date(request.form["date"])
        guests = int(request.form["guests"])
        if guests <= 0:
            raise ValueError("人数は1以上にしてください")
    except (ValueError, KeyError) as e:
        flash(f"入力が正しくありません: {e}")
        return redirect(url_for("reservations"))

    conn = get_db()
    conn.execute(
        "INSERT INTO reservations (date, guests, age_group, group_type) VALUES (?,?,?,?)",
        (d, guests, request.form.get("age_group", "").strip(),
         request.form.get("group_type", "").strip()),
    )
    conn.commit()
    conn.close()
    flash(f"{d} に {guests}人の予約を追加しました")
    return redirect(url_for("reservations"))


@app.route("/reservations/<int:rid>/delete", methods=["POST"])
@admin_required
def delete_reservation(rid):
    conn = get_db()
    conn.execute("DELETE FROM reservations WHERE id = ?", (rid,))
    conn.commit()
    conn.close()
    flash("予約を削除しました")
    return redirect(url_for("reservations"))


@app.route("/reservations/upload", methods=["POST"])
@admin_required
def upload_reservations():
    f = request.files.get("file")
    if not f or not f.filename:
        flash("ファイルを選択してください")
        return redirect(url_for("reservations"))

    raw = f.read()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp932")

    rows = []
    try:
        for r in csv.DictReader(io.StringIO(text)):
            rows.append((
                parse_date(r["date"]),
                int(r["guests"]),
                (r.get("age_group") or "").strip(),
                (r.get("group_type") or "").strip(),
            ))
    except KeyError as e:
        flash(f"CSVに列がありません: {e}。1行目は date,guests,age_group,group_type にしてください")
        return redirect(url_for("reservations"))
    except ValueError as e:
        flash(f"CSVの内容が正しくありません: {e}")
        return redirect(url_for("reservations"))

    conn = get_db()
    for d in {r[0] for r in rows}:
        conn.execute("DELETE FROM reservations WHERE date = ?", (d,))
    conn.executemany(
        "INSERT INTO reservations (date, guests, age_group, group_type) VALUES (?,?,?,?)", rows
    )
    conn.commit()
    conn.close()
    flash(f"{len(rows)}件を取り込みました")
    return redirect(url_for("reservations"))


@app.route("/reservations/clear", methods=["POST"])
@admin_required
def clear_reservations():
    conn = get_db()
    conn.execute("DELETE FROM reservations")
    conn.commit()
    conn.close()
    flash("予約データをすべて削除しました")
    return redirect(url_for("reservations"))


if __name__ == "__main__":
    init_db()
    debug = os.environ.get("FLASK_DEBUG") == "1"
    if os.environ.get("DEMO_RESERVATIONS") == "1" and (not debug or is_running_from_reloader()):
        Thread(target=run_demo_reservation_simulator, daemon=True).start()
    app.run(debug=debug)
