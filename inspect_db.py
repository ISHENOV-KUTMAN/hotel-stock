import sqlite3

conn = sqlite3.connect("stock.db")
cur = conn.cursor()

tables = cur.execute(
    "SELECT name FROM sqlite_master WHERE type='table'"
).fetchall()

for (name,) in tables:
    print("=" * 40)
    print("TABLE:", name)
    cols = cur.execute(f'PRAGMA table_info("{name}")').fetchall()
    col_names = [c[1] for c in cols]
    print("COLUMNS:", col_names)

    # Колдонуучуга окшош таблицаларды гана көрсөтөбүз
    if any("pass" in c.lower() for c in col_names):
        rows = cur.execute(f'SELECT * FROM "{name}"').fetchall()
        for row in rows:
            safe = []
            for col, val in zip(col_names, row):
                if "pass" in col.lower() and isinstance(val, str):
                    safe.append(f"{col}={val[:20]}...")  # хэштин башы гана
                else:
                    safe.append(f"{col}={val}")
            print("  ", ", ".join(safe))

conn.close()