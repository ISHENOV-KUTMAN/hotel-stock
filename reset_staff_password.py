import sqlite3
from werkzeug.security import generate_password_hash

# --- Бул жерге жаңы паролду жазыңыз ---
NEW_PASSWORD = "ishenov.1977"
USERNAME = "staff"
# ----------------------------------------

conn = sqlite3.connect("stock.db")
cur = conn.cursor()

new_hash = generate_password_hash(NEW_PASSWORD)

cur.execute(
    "UPDATE users SET password_hash = ? WHERE username = ?",
    (new_hash, USERNAME),
)
conn.commit()

print(f"Жаңыланды: {cur.rowcount} сап өзгөртүлдү (username={USERNAME})")
print("Жаңы пароль:", NEW_PASSWORD)

conn.close()