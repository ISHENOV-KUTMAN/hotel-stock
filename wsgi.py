import os

from app import app, init_db


required_settings = ("DATABASE_URL", "SECRET_KEY", "ADMIN_PASSWORD", "STAFF_PASSWORD")
missing_settings = [name for name in required_settings if not os.environ.get(name)]
if missing_settings:
    raise RuntimeError(
        "Missing required deployment settings: " + ", ".join(missing_settings)
    )

init_db()
