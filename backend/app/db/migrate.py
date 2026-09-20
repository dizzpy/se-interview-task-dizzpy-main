import os
import datetime
from app.db.sqlite import get_connection

MIGRATIONS_DIR = os.path.join(os.path.dirname(__file__), "migrations")

# returns sorted list of (version, filename) for every .sql file present
def discover_migrations():
    files = sorted(f for f in os.listdir(MIGRATIONS_DIR) if f.endswith(".sql"))
    return [(int(f.split("_")[0]), f) for f in files]

# applies any migration whose version is not yet recorded
def run_migrations():
    conn = get_connection()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations "
        "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    applied = {row["version"] for row in conn.execute("SELECT version FROM schema_migrations")}
    for version, filename in discover_migrations():
        if version in applied:
            continue
        path = os.path.join(MIGRATIONS_DIR, filename)
        with open(path) as f:
            conn.executescript(f.read())
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (version, datetime.datetime.utcnow().isoformat()),
        )
        conn.commit()
        print(f"applied migration {filename}")
    conn.close()
