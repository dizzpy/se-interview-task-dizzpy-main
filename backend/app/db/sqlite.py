import sqlite3
import os

# single place that knows the db path and connection settings
def get_connection():
    db_path = os.environ.get("SQLITE_DB_PATH", "./data/app.db")
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    # sqlite allows one writer at a time, so a request losing the quota transaction waits here instead of erroring
    conn.execute("PRAGMA busy_timeout=5000")
    conn.row_factory = sqlite3.Row
    return conn
