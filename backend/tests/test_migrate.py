import importlib
import os
import sqlite3
import subprocess
import sys
import tempfile

from app.db import migrate as migrate_module
from app.db import sqlite as sqlite_module

# tests/ sits directly under backend/, which is where the script and its venv-relative imports expect to be
BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INIT_DB_SCRIPT = os.path.join(BACKEND_DIR, "scripts", "init_db.py")

# migrations should build every table the schema defines, starting from an empty file
def test_run_migrations_creates_all_tables(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = os.path.join(tmp_dir, "test.db")
        monkeypatch.setenv("SQLITE_DB_PATH", db_path)
        importlib.reload(sqlite_module)
        importlib.reload(migrate_module)

        migrate_module.run_migrations()

        conn = sqlite_module.get_connection()
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        conn.close()

        table_names = {row["name"] for row in rows}
        expected_tables = {
            "users",
            "sessions",
            "containers",
            "container_access",
            "audit_log",
            "metrics_latest",
            "schema_migrations",
        }
        assert expected_tables.issubset(table_names)


# install.sh runs the script, not the module, so this covers the sys.path shim a module-level import never exercises
def test_init_db_script_builds_a_database_from_nothing(tmp_path):
    db_path = tmp_path / "fresh" / "app.db"

    env = dict(os.environ, SQLITE_DB_PATH=str(db_path))
    result = subprocess.run(
        [sys.executable, INIT_DB_SCRIPT], capture_output=True, text=True, env=env, cwd=str(tmp_path)
    )

    assert result.returncode == 0, result.stderr
    assert "database ready" in result.stdout
    assert db_path.exists()

    conn = sqlite3.connect(db_path)
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    versions = [row[0] for row in conn.execute("SELECT version FROM schema_migrations ORDER BY version")]
    conn.close()

    assert {"users", "containers", "metrics_latest", "schema_migrations"}.issubset(tables)
    assert versions == [1, 2]


# install.sh may run against a machine that is already set up, so a second run must not reapply anything
def test_running_the_script_twice_changes_nothing(tmp_path):
    db_path = tmp_path / "app.db"
    env = dict(os.environ, SQLITE_DB_PATH=str(db_path))

    first = subprocess.run([sys.executable, INIT_DB_SCRIPT], capture_output=True, text=True, env=env)
    second = subprocess.run([sys.executable, INIT_DB_SCRIPT], capture_output=True, text=True, env=env)

    assert (first.returncode, second.returncode) == (0, 0)

    # the first run announces each migration, the second has nothing left to announce
    assert "applied migration" in first.stdout
    assert "applied migration" not in second.stdout

    conn = sqlite3.connect(db_path)
    applied = conn.execute("SELECT count(*) FROM schema_migrations").fetchone()[0]
    conn.close()

    assert applied == 2
