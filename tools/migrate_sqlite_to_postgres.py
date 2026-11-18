import argparse
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as hotel


TABLES = (
    "items",
    "users",
    "reservations",
    "factors",
    "hk_log",
    "food_log",
    "orders",
    "inventory_batches",
    "inventory_history",
    "app_migrations",
)
SERIAL_TABLES = (
    "items",
    "users",
    "reservations",
    "factors",
    "orders",
    "inventory_batches",
    "inventory_history",
)


def migrate(source_path):
    if not hotel.DATABASE_URL:
        raise RuntimeError("Set DATABASE_URL to the destination PostgreSQL database.")
    if not os.path.isfile(source_path):
        raise FileNotFoundError("SQLite database not found: " + source_path)

    hotel.init_db()
    source = sqlite3.connect(source_path)
    target = hotel.get_db()
    try:
        source_tables = {
            row[0] for row in source.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        missing_tables = set(TABLES) - source_tables
        if missing_tables:
            raise RuntimeError(
                "SQLite database is missing tables: "
                + ", ".join(sorted(missing_tables))
            )

        for table in TABLES:
            target.execute("DELETE FROM " + table)

        for table in TABLES:
            cursor = source.execute("SELECT * FROM " + table)
            columns = [description[0] for description in cursor.description]
            column_sql = ", ".join(
                '"' + column.replace('"', '""') + '"' for column in columns
            )
            placeholders = ", ".join("?" for _ in columns)
            insert_sql = (
                "INSERT INTO " + table + " (" + column_sql + ") "
                "VALUES (" + placeholders + ")"
            )
            target.executemany(insert_sql, cursor.fetchall())

        for table in SERIAL_TABLES:
            target.execute(
                "SELECT setval(pg_get_serial_sequence(?, 'id'), "
                "COALESCE(MAX(id), 1), MAX(id) IS NOT NULL) FROM " + table,
                (table,),
            )
        target.commit()
        print("SQLite data copied to PostgreSQL successfully.")
    finally:
        source.close()
        target.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Replace PostgreSQL data with a copy of the local SQLite database."
    )
    parser.add_argument("--source", default=hotel.DB, help="Path to stock.db")
    parser.add_argument(
        "--replace",
        action="store_true",
        help="Confirm that existing PostgreSQL data will be overwritten.",
    )
    arguments = parser.parse_args()
    if not arguments.replace:
        parser.error("Pass --replace to confirm overwriting the destination database.")
    migrate(os.path.abspath(arguments.source))
