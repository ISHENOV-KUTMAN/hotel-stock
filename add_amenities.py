"""アメニティ・食材を stock.db に追加するスクリプト。
app.py と同じフォルダ（hotel-stock）に置いて  python add_amenities.py  を実行してください。
すでにある品目（全角/半角の違いは無視）は追加せず、足りないものだけ追加します。
"""
import os
import sqlite3
import unicodedata

# このスクリプトと同じフォルダの stock.db を使う（実行する場所に関係なく同じ DB を見る）
DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "stock.db")

# (名前, 在庫, 1人あたりの使用数, 最小在庫, 納品日数)
AMENITIES = [
    ("くし", 100, 1, 20, 3),
    ("歯ブラシ", 100, 1, 20, 3),
    ("シャンプー", 100, 1, 20, 3),
    ("コンディショナー", 100, 1, 20, 3),
    ("ボディーソープ", 100, 1, 20, 3),
    ("コーヒー(パック)", 100, 1, 20, 2),
    ("紅茶(パック)", 100, 1, 20, 2),
    ("剃刀", 100, 1, 20, 3),
]

# (名前, 在庫, 1人あたりの使用数, 最小在庫, 納品日数)
FOODS = [
    ("米(kg)", 30, 0.15, 5, 2),
    ("卵(個)", 120, 0.5, 30, 2),
    ("納豆(パック)", 100, 0.5, 20, 2),
    ("味噌汁(食)", 100, 1, 20, 2),
    ("ヨーグルト(個)", 100, 0.7, 20, 2),
]


def norm(s):
    return unicodedata.normalize("NFKC", s).strip()


if not os.path.exists(DB):
    raise SystemExit(f"stock.db が見つかりません: {DB}\napp.py と同じフォルダに置いてください。")

conn = sqlite3.connect(DB)
existing = {norm(r[0]) for r in conn.execute("SELECT name FROM items")}

added = []
for category, items in (("アメニティ", AMENITIES), ("食材", FOODS)):
    for name, stock, per_guest, min_stock, lead_days in items:
        if norm(name) in existing:
            continue
        conn.execute(
            "INSERT INTO items (name, category, stock, per_guest, min_stock, lead_days, expiry_date) "
            "VALUES (?,?,?,?,?,?,NULL)",
            (name, category, stock, per_guest, min_stock, lead_days),
        )
        added.append(name)
        existing.add(norm(name))

conn.commit()
print("使用したDB:", DB)
print("追加:", "、".join(added) if added else "なし（すべて登録済み）")
print("現在の品目:", "、".join(r[0] for r in conn.execute("SELECT name FROM items ORDER BY category, name")))
conn.close()