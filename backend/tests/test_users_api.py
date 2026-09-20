import datetime
import json

import pytest
from tinyflux import Point

from app.services import lxd_client
from app.tsdb import store
from tests.conftest import CAPACITY, cookie_for, grant_access, make_container, make_user

INVITE_BODY = {
    "email": "invited@example.com",
    "quota_ram_mb": 2048,
    "quota_cpu_cores": 2,
    "quota_disk_gb": 20,
}


# /usage reads the host denominator from lxd, so these tests stub it rather than needing a real daemon
@pytest.fixture
def fake_capacity(monkeypatch):
    monkeypatch.setattr(lxd_client, "get_client", lambda: object())
    monkeypatch.setattr(lxd_client, "host_capacity", lambda client: CAPACITY)


def _admin_and_user(db):
    return make_user(db, "admin@example.com", role="admin"), make_user(db, "user@example.com")


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("GET", "/users", None),
        ("POST", "/users/invite", INVITE_BODY),
        ("PATCH", "/users/1", {"role": "admin"}),
        ("GET", "/usage", None),
        ("POST", "/containers/1/access", {"user_id": 1}),
        ("DELETE", "/containers/1/access/1", None),
    ],
)
def test_user_management_is_admin_only(client, db, method, path, body):
    user = make_user(db, "user@example.com")

    result = client.simulate_request(
        method=method, path=path, json=body, cookies=cookie_for(db, user)
    )

    assert result.status_code == 403


@pytest.mark.parametrize("path", ["/users", "/usage"])
def test_user_management_requires_a_session(client, path):
    assert client.simulate_get(path).status_code == 401


def test_inviting_creates_an_invited_user_with_their_quota(client, db):
    admin = make_user(db, "admin@example.com", role="admin")

    result = client.simulate_post("/users/invite", json=INVITE_BODY, cookies=cookie_for(db, admin))

    assert result.status_code == 201
    assert result.json["status"] == "invited"
    assert result.json["quota"] == {"ram_mb": 2048, "cpu_cores": 2, "disk_gb": 20}

    row = db.execute("SELECT * FROM users WHERE email = 'invited@example.com'").fetchone()
    assert row["invited_by"] == admin["id"]
    assert row["google_sub"] is None


def test_inviting_writes_an_audit_row(client, db):
    admin = make_user(db, "admin@example.com", role="admin")

    client.simulate_post("/users/invite", json=INVITE_BODY, cookies=cookie_for(db, admin))

    row = db.execute("SELECT * FROM audit_log WHERE action = 'user.invite'").fetchone()
    assert row["actor_user_id"] == admin["id"]
    assert json.loads(row["details_json"])["email"] == "invited@example.com"


@pytest.mark.parametrize(
    "body",
    [
        {"email": "not-an-email"},
        {"email": ""},
        {"email": "a@b.com", "quota_ram_mb": -1},
        {"email": "a@b.com", "quota_cpu_cores": "two"},
        {"email": "a@b.com", "quota_disk_gb": True},
    ],
)
def test_an_invalid_invite_is_rejected(client, db, body):
    admin = make_user(db, "admin@example.com", role="admin")

    result = client.simulate_post("/users/invite", json=body, cookies=cookie_for(db, admin))

    assert result.status_code == 400


def test_inviting_an_existing_email_is_a_conflict(client, db):
    admin = make_user(db, "admin@example.com", role="admin")
    make_user(db, "invited@example.com")

    result = client.simulate_post("/users/invite", json=INVITE_BODY, cookies=cookie_for(db, admin))

    assert result.status_code == 409


def test_listing_users_shows_role_status_quota_and_what_they_have_allocated(client, db):
    admin, user = _admin_and_user(db)
    make_container(db, "web-01", user["id"], ram_mb=512, cpu_cores=1, disk_gb=5)
    make_container(db, "web-02", user["id"], ram_mb=256, cpu_cores=1, disk_gb=3)

    result = client.simulate_get("/users", cookies=cookie_for(db, admin))

    assert result.status_code == 200
    listed = {row["email"]: row for row in result.json}
    assert listed["user@example.com"]["allocated"] == {
        "ram_mb": 768,
        "cpu_cores": 2,
        "disk_gb": 8,
    }
    assert listed["admin@example.com"]["allocated"] == {"ram_mb": 0, "cpu_cores": 0, "disk_gb": 0}
    assert listed["user@example.com"]["role"] == "user"


def test_patching_changes_role_and_quota_in_one_request(client, db):
    admin, user = _admin_and_user(db)

    result = client.simulate_patch(
        f"/users/{user['id']}",
        json={"role": "admin", "quota_ram_mb": 4096},
        cookies=cookie_for(db, admin),
    )

    assert result.status_code == 200
    assert result.json["role"] == "admin"
    assert result.json["quota"]["ram_mb"] == 4096


@pytest.mark.parametrize(
    "body",
    [
        {"role": "superuser"},
        {"status": "invited"},
        {"status": "deleted"},
        {"quota_ram_mb": -5},
        {},
    ],
)
def test_an_invalid_patch_is_rejected(client, db, body):
    admin, user = _admin_and_user(db)

    result = client.simulate_patch(
        f"/users/{user['id']}", json=body, cookies=cookie_for(db, admin)
    )

    assert result.status_code == 400


def test_patching_a_user_that_does_not_exist_is_a_404(client, db):
    admin = make_user(db, "admin@example.com", role="admin")

    result = client.simulate_patch(
        "/users/999", json={"role": "admin"}, cookies=cookie_for(db, admin)
    )

    assert result.status_code == 404


# this is the requirement restated at the api level, revoking has to bite on the very next request
def test_revoking_a_user_kills_their_live_session_immediately(client, db):
    admin, user = _admin_and_user(db)
    cookies = cookie_for(db, user)

    assert client.simulate_get("/auth/me", cookies=cookies).status_code == 200

    revoked = client.simulate_patch(
        f"/users/{user['id']}", json={"status": "revoked"}, cookies=cookie_for(db, admin)
    )

    assert revoked.status_code == 200
    assert client.simulate_get("/auth/me", cookies=cookies).status_code == 401
    assert db.execute("SELECT 1 FROM sessions WHERE user_id = ?", (user["id"],)).fetchone()


# the session row survives revocation, so re-activating the account must make the same cookie work again
def test_reactivating_a_user_restores_their_session(client, db):
    admin, user = _admin_and_user(db)
    cookies = cookie_for(db, user)

    client.simulate_patch(
        f"/users/{user['id']}", json={"status": "revoked"}, cookies=cookie_for(db, admin)
    )
    client.simulate_patch(
        f"/users/{user['id']}", json={"status": "active"}, cookies=cookie_for(db, admin)
    )

    assert client.simulate_get("/auth/me", cookies=cookies).status_code == 200


@pytest.mark.parametrize("body", [{"role": "user"}, {"status": "revoked"}])
def test_the_last_admin_cannot_be_demoted_or_revoked(client, db, body):
    admin = make_user(db, "admin@example.com", role="admin")

    result = client.simulate_patch(
        f"/users/{admin['id']}", json=body, cookies=cookie_for(db, admin)
    )

    assert result.status_code == 409
    assert db.execute("SELECT role FROM users WHERE id = ?", (admin["id"],)).fetchone()[0] == "admin"


def test_an_admin_can_be_demoted_once_a_second_admin_exists(client, db):
    admin = make_user(db, "admin@example.com", role="admin")
    other = make_user(db, "admin2@example.com", role="admin")

    result = client.simulate_patch(
        f"/users/{other['id']}", json={"role": "user"}, cookies=cookie_for(db, admin)
    )

    assert result.status_code == 200


def test_granting_access_inserts_the_row_and_makes_the_container_visible(client, db):
    admin, owner = _admin_and_user(db)
    guest = make_user(db, "guest@example.com")
    container = make_container(db, "shared", owner["id"])

    result = client.simulate_post(
        f"/containers/{container['id']}/access",
        json={"user_id": guest["id"]},
        cookies=cookie_for(db, admin),
    )

    assert result.status_code == 201
    assert db.execute(
        "SELECT 1 FROM container_access WHERE container_id = ? AND user_id = ?",
        (container["id"], guest["id"]),
    ).fetchone()

    visible = client.simulate_get("/containers", cookies=cookie_for(db, guest))
    assert [row["name"] for row in visible.json] == ["shared"]


# an admin clicking grant twice is not an error, the second call reports that nothing changed
def test_granting_the_same_access_twice_is_idempotent(client, db):
    admin, owner = _admin_and_user(db)
    guest = make_user(db, "guest@example.com")
    container = make_container(db, "shared", owner["id"])
    body = {"user_id": guest["id"]}

    first = client.simulate_post(
        f"/containers/{container['id']}/access", json=body, cookies=cookie_for(db, admin)
    )
    second = client.simulate_post(
        f"/containers/{container['id']}/access", json=body, cookies=cookie_for(db, admin)
    )

    assert (first.status_code, second.status_code) == (201, 200)
    assert second.json["granted"] is False

    count = db.execute(
        "SELECT COUNT(*) FROM container_access WHERE container_id = ?", (container["id"],)
    ).fetchone()[0]
    assert count == 1


def test_revoking_access_removes_the_row_and_hides_the_container(client, db):
    admin, owner = _admin_and_user(db)
    guest = make_user(db, "guest@example.com")
    container = make_container(db, "shared", owner["id"])
    grant_access(db, container["id"], guest["id"], admin["id"])

    result = client.simulate_delete(
        f"/containers/{container['id']}/access/{guest['id']}", cookies=cookie_for(db, admin)
    )

    assert result.status_code == 204
    assert not db.execute(
        "SELECT 1 FROM container_access WHERE container_id = ?", (container["id"],)
    ).fetchone()

    visible = client.simulate_get("/containers", cookies=cookie_for(db, guest))
    assert visible.json == []


def test_revoking_an_access_grant_that_is_not_there_is_a_404(client, db):
    admin, owner = _admin_and_user(db)
    container = make_container(db, "shared", owner["id"])

    result = client.simulate_delete(
        f"/containers/{container['id']}/access/{owner['id']}", cookies=cookie_for(db, admin)
    )

    assert result.status_code == 404


def test_granting_access_to_a_revoked_user_is_refused(client, db):
    admin, owner = _admin_and_user(db)
    revoked = make_user(db, "gone@example.com", status="revoked")
    container = make_container(db, "shared", owner["id"])

    result = client.simulate_post(
        f"/containers/{container['id']}/access",
        json={"user_id": revoked["id"]},
        cookies=cookie_for(db, admin),
    )

    assert result.status_code == 409


def test_granting_access_on_a_container_that_does_not_exist_is_a_404(client, db):
    admin, user = _admin_and_user(db)

    result = client.simulate_post(
        "/containers/999/access", json={"user_id": user["id"]}, cookies=cookie_for(db, admin)
    )

    assert result.status_code == 404


def test_granting_access_to_a_user_that_does_not_exist_is_a_404(client, db):
    admin, owner = _admin_and_user(db)
    container = make_container(db, "shared", owner["id"])

    result = client.simulate_post(
        f"/containers/{container['id']}/access",
        json={"user_id": 999},
        cookies=cookie_for(db, admin),
    )

    assert result.status_code == 404


def test_usage_reports_host_totals_against_what_is_allocated(client, db, fake_capacity):
    admin, user = _admin_and_user(db)
    make_container(db, "web-01", user["id"], ram_mb=1024, cpu_cores=2, disk_gb=10)

    result = client.simulate_get("/usage", cookies=cookie_for(db, admin))

    assert result.status_code == 200
    host = result.json["host"]
    assert host["capacity"] == {"ram_mb": 6144, "cpu_cores": 4, "disk_gb": 38}
    assert host["allocated"] == {"ram_mb": 1024, "cpu_cores": 2, "disk_gb": 10}
    assert host["available"] == {"ram_mb": 5120, "cpu_cores": 2, "disk_gb": 28}


def test_usage_reports_each_user_against_their_quota(client, db, fake_capacity):
    admin = make_user(db, "admin@example.com", role="admin")
    user = make_user(db, "user@example.com", ram_mb=2048, cpu_cores=4, disk_gb=20)
    make_container(db, "web-01", user["id"], ram_mb=1024, cpu_cores=1, disk_gb=5)

    result = client.simulate_get("/usage", cookies=cookie_for(db, admin))

    listed = {row["email"]: row for row in result.json["users"]}
    assert listed["user@example.com"]["remaining"] == {
        "ram_mb": 1024,
        "cpu_cores": 3,
        "disk_gb": 15,
    }
    assert listed["user@example.com"]["quota_enforced"] is True
    assert listed["admin@example.com"]["quota_enforced"] is False


def test_usage_reports_per_container_consumption_from_the_time_series(client, db, fake_capacity):
    admin, user = _admin_and_user(db)
    container = make_container(db, "web-01", user["id"], uuid="uuid-web-01")

    now = datetime.datetime.now(datetime.timezone.utc)
    tsdb = store.open_db()
    tsdb.insert_multiple(
        [
            store.make_point(
                "uuid-web-01",
                {"cpu_pct": cpu, "mem_used_mb": 200.0, "rx_bytes": 1000.0 * (3 - index)},
                when=now - datetime.timedelta(minutes=index),
            )
            for index, cpu in enumerate([10.0, 30.0, 20.0])
        ]
    )
    tsdb.close()

    result = client.simulate_get("/usage?range=1h", cookies=cookie_for(db, admin))

    consumption = result.json["containers"][0]["consumption"]
    assert result.json["containers"][0]["container_id"] == container["id"]
    assert consumption["samples"] == 3
    assert consumption["cpu_pct_avg"] == 20.0
    assert consumption["cpu_pct_max"] == 30.0
    # rx_bytes is a cumulative counter, so consumption is the delta across the window and not the sum
    assert consumption["rx_bytes"] == 2000


def test_usage_reports_a_container_with_no_history_as_zero_samples(client, db, fake_capacity):
    admin, user = _admin_and_user(db)
    make_container(db, "web-01", user["id"])

    result = client.simulate_get("/usage", cookies=cookie_for(db, admin))

    assert result.json["containers"][0]["consumption"] == {"samples": 0}


def test_usage_rejects_a_range_it_does_not_serve(client, db, fake_capacity):
    admin = make_user(db, "admin@example.com", role="admin")

    result = client.simulate_get("/usage?range=7d", cookies=cookie_for(db, admin))

    assert result.status_code == 400


def test_usage_returns_503_when_lxd_is_down(client, db, monkeypatch):
    admin = make_user(db, "admin@example.com", role="admin")

    def down():
        raise lxd_client.LXDUnavailable("socket missing")

    monkeypatch.setattr(lxd_client, "get_client", down)

    result = client.simulate_get("/usage", cookies=cookie_for(db, admin))

    assert result.status_code == 503
