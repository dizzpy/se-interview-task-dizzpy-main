import asyncio

import falcon.testing
import pytest

from app.db.migrate import run_migrations
from app.db.repos.sessions import create_session
from app.db.sqlite import get_connection

# mirrors the shape of a real GET /host/capacity on the dev host, so validation tests bound against real numbers
CAPACITY = {
    "memory": {"total_mb": 6144, "used_mb": 3000, "free_mb": 3144},
    "cpu": {"total_cores": 4, "architecture": "aarch64"},
    "storage_pools": [{"name": "default", "driver": "dir", "total_gb": 38, "used_gb": 9, "free_gb": 29}],
    "network_bridges": ["lxdbr0"],
    "images": [
        {
            "aliases": ["ubuntu/22.04"],
            "fingerprint": "aec37ba53b459d53193bf6d58fb9766b8267ce65d37e558388f17e0000d02a51",
            "description": "ubuntu 22.04 LTS arm64",
        }
    ],
}


# asyncio.run() in the authz tests clears the current loop, and falcon's test client needs one to exist
@pytest.fixture(autouse=True)
def event_loop():
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    yield loop
    loop.close()


# every test gets its own database file, so nothing here can touch the developer's real data/app.db
@pytest.fixture
def db(tmp_path, monkeypatch):
    db_file = tmp_path / "test.db"
    monkeypatch.setenv("SQLITE_DB_PATH", str(db_file))
    monkeypatch.setenv("TINYFLUX_DB_PATH", str(tmp_path / "test.tinyflux"))
    run_migrations()

    conn = get_connection()
    yield conn
    conn.close()


@pytest.fixture
def client(db):
    from app.main import app

    return falcon.testing.TestClient(app)


# the schema defaults every quota to zero, so a test user needs an explicit budget before it can create anything
def make_user(conn, email, role="user", status="active", ram_mb=8192, cpu_cores=8, disk_gb=100):
    cur = conn.execute(
        "INSERT INTO users "
        "(email, role, status, quota_ram_mb, quota_cpu_cores, quota_disk_gb, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, datetime('now'))",
        (email, role, status, ram_mb, cpu_cores, disk_gb),
    )
    conn.commit()
    return conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()


# tests authenticate the same way a browser does, by presenting a real session row's id as a cookie
def cookie_for(conn, user):
    return {"session_id": create_session(conn, user["id"], "pytest", "127.0.0.1")}


def make_container(conn, name, owner_user_id, uuid=None, ram_mb=512, cpu_cores=1, disk_gb=5):
    cur = conn.execute(
        "INSERT INTO containers "
        "(lxd_uuid, lxd_name, owner_user_id, ram_mb, cpu_cores, disk_gb, image, storage_pool, "
        "network, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 'ubuntu/22.04', 'default', 'lxdbr0', datetime('now'))",
        (uuid or f"uuid-{name}", name, owner_user_id, ram_mb, cpu_cores, disk_gb),
    )
    conn.commit()
    return conn.execute("SELECT * FROM containers WHERE id = ?", (cur.lastrowid,)).fetchone()


def grant_access(conn, container_id, user_id, granted_by):
    conn.execute(
        "INSERT INTO container_access (container_id, user_id, granted_at, granted_by) "
        "VALUES (?, ?, datetime('now'), ?)",
        (container_id, user_id, granted_by),
    )
    conn.commit()
