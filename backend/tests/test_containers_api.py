import json
import types

import pytest

from app.db.sqlite import get_connection
from app.services import lxd_client
from tests.conftest import CAPACITY, cookie_for, grant_access, make_container, make_user

CREATE_BODY = {
    "name": "web-01",
    "image": "ubuntu/22.04",
    "ram_mb": 512,
    "cpu_cores": 1,
    "disk_gb": 5,
}


class FakeInstance:
    def __init__(self, name, uuid="uuid-created"):
        self.name = name
        self.expanded_config = {"volatile.uuid": uuid}


# replaces every lxd call the resource makes, so these tests assert our logic and never touch a real daemon
@pytest.fixture
def fake_lxd(monkeypatch):
    calls = []
    real_run_action = lxd_client.run_action

    def get_client():
        return object()

    def host_capacity(client):
        return CAPACITY

    def create_instance(client, spec):
        calls.append(("create", spec["name"]))
        return FakeInstance(spec["name"])

    def run_action(client, name, action):
        calls.append(("action", name, action))

    def update_limits(client, name, ram_mb, cpu_cores, disk_gb):
        calls.append(("limits", name, ram_mb, cpu_cores, disk_gb))

    def delete_instance(client, name):
        calls.append(("delete", name))

    monkeypatch.setattr(lxd_client, "get_client", get_client)
    monkeypatch.setattr(lxd_client, "host_capacity", host_capacity)
    monkeypatch.setattr(lxd_client, "create_instance", create_instance)
    monkeypatch.setattr(lxd_client, "run_action", run_action)
    monkeypatch.setattr(lxd_client, "update_limits", update_limits)
    monkeypatch.setattr(lxd_client, "delete_instance", delete_instance)

    return types.SimpleNamespace(calls=calls, real_run_action=real_run_action)


def test_listing_requires_a_session(client):
    assert client.simulate_get("/containers").status_code == 401


def test_admin_sees_every_container(client, db):
    admin = make_user(db, "admin@example.com", role="admin")
    owner = make_user(db, "owner@example.com")
    make_container(db, "web-01", owner["id"])
    make_container(db, "web-02", owner["id"])

    result = client.simulate_get("/containers", cookies=cookie_for(db, admin))

    assert result.status_code == 200
    assert {c["name"] for c in result.json} == {"web-01", "web-02"}


def test_a_user_sees_only_their_own_containers(client, db):
    owner = make_user(db, "owner@example.com")
    other = make_user(db, "other@example.com")
    make_container(db, "mine", owner["id"])
    make_container(db, "theirs", other["id"])

    result = client.simulate_get("/containers", cookies=cookie_for(db, owner))

    assert [c["name"] for c in result.json] == ["mine"]


def test_a_granted_container_becomes_visible(client, db):
    admin = make_user(db, "admin@example.com", role="admin")
    owner = make_user(db, "owner@example.com")
    guest = make_user(db, "guest@example.com")
    container = make_container(db, "shared", owner["id"])
    grant_access(db, container["id"], guest["id"], admin["id"])

    result = client.simulate_get("/containers", cookies=cookie_for(db, guest))

    assert [c["name"] for c in result.json] == ["shared"]


def test_a_soft_deleted_container_disappears_from_the_list(client, db):
    owner = make_user(db, "owner@example.com")
    container = make_container(db, "gone", owner["id"])
    db.execute("UPDATE containers SET deleted_at = datetime('now') WHERE id = ?", (container["id"],))
    db.commit()

    result = client.simulate_get("/containers", cookies=cookie_for(db, owner))

    assert result.json == []


# the "unassigned container returns 403" requirement, stated once per verb a container user may actually reach
@pytest.mark.parametrize(
    "method,path_suffix,body",
    [
        ("GET", "", None),
        ("GET", "/history", None),
        ("POST", "/exec", {"command": "ls"}),
    ],
)
def test_an_unassigned_container_returns_403(client, db, fake_lxd, method, path_suffix, body):
    owner = make_user(db, "owner@example.com")
    stranger = make_user(db, "stranger@example.com")
    container = make_container(db, "not-yours", owner["id"])

    result = client.simulate_request(
        method=method,
        path=f"/containers/{container['id']}{path_suffix}",
        json=body,
        cookies=cookie_for(db, stranger),
    )

    assert result.status_code == 403


# the brief reserves create, update and delete for admins, so the refusal is by role and not by assignment
@pytest.mark.parametrize(
    "method,path_suffix,body",
    [
        ("PATCH", "", {"action": "start"}),
        ("PATCH", "", {"limits": {"ram_mb": 1024, "cpu_cores": 1, "disk_gb": 5}}),
        ("DELETE", "?confirm=true", None),
    ],
)
def test_a_container_user_cannot_write_even_to_their_own_container(
    client, db, fake_lxd, method, path_suffix, body
):
    owner = make_user(db, "owner@example.com")
    container = make_container(db, "mine", owner["id"])

    result = client.simulate_request(
        method=method,
        path=f"/containers/{container['id']}{path_suffix}",
        json=body,
        cookies=cookie_for(db, owner),
    )

    assert result.status_code == 403
    assert fake_lxd.calls == []


def test_a_container_user_cannot_create_a_container(client, db, fake_lxd):
    user = make_user(db, "user@example.com")

    result = client.simulate_post("/containers", json=CREATE_BODY, cookies=cookie_for(db, user))

    assert result.status_code == 403
    assert fake_lxd.calls == []


# reading stays open to both roles, otherwise the admin-only writes would have taken the whole resource with them
def test_a_container_user_can_still_read_their_own_container(client, db):
    owner = make_user(db, "owner@example.com")
    container = make_container(db, "mine", owner["id"])

    result = client.simulate_get(f"/containers/{container['id']}", cookies=cookie_for(db, owner))

    assert result.status_code == 200
    assert result.json["name"] == "mine"


def test_a_container_that_does_not_exist_returns_404(client, db):
    user = make_user(db, "user@example.com")

    result = client.simulate_get("/containers/999", cookies=cookie_for(db, user))

    assert result.status_code == 404


# 403 and 404 must stay distinct, collapsing them would hide a real permission bug behind a not-found
def test_403_and_404_are_not_the_same_answer(client, db):
    owner = make_user(db, "owner@example.com")
    stranger = make_user(db, "stranger@example.com")
    container = make_container(db, "not-yours", owner["id"])
    cookies = cookie_for(db, stranger)

    forbidden = client.simulate_get(f"/containers/{container['id']}", cookies=cookies)
    missing = client.simulate_get("/containers/999", cookies=cookies)

    assert (forbidden.status_code, missing.status_code) == (403, 404)


def test_creating_a_container_writes_lxd_then_the_row(client, db, fake_lxd):
    admin = make_user(db, "admin@example.com", role="admin")

    result = client.simulate_post("/containers", json=CREATE_BODY, cookies=cookie_for(db, admin))

    assert result.status_code == 201
    assert result.json["name"] == "web-01"
    assert result.json["limits"] == {"ram_mb": 512, "cpu_cores": 1, "disk_gb": 5}
    assert ("create", "web-01") in fake_lxd.calls

    row = db.execute("SELECT * FROM containers WHERE lxd_name = 'web-01'").fetchone()
    assert row["lxd_uuid"] == "uuid-created"
    assert row["owner_user_id"] == admin["id"]


def test_creating_a_container_writes_an_audit_row(client, db, fake_lxd):
    admin = make_user(db, "admin@example.com", role="admin")

    client.simulate_post("/containers", json=CREATE_BODY, cookies=cookie_for(db, admin))

    row = db.execute("SELECT * FROM audit_log WHERE action = 'container.create'").fetchone()
    assert row["actor_user_id"] == admin["id"]
    assert json.loads(row["details_json"])["name"] == "web-01"


def test_server_side_validation_rejects_a_bad_spec_even_though_the_ui_validates_too(
    client, db, fake_lxd
):
    admin = make_user(db, "admin@example.com", role="admin")

    result = client.simulate_post(
        "/containers", json=dict(CREATE_BODY, ram_mb=999999), cookies=cookie_for(db, admin)
    )

    assert result.status_code == 400
    assert "ram_mb exceeds host memory" in result.json["description"]
    assert fake_lxd.calls == []


def test_a_duplicate_live_name_is_a_conflict(client, db, fake_lxd):
    admin = make_user(db, "admin@example.com", role="admin")
    make_container(db, "web-01", admin["id"])

    result = client.simulate_post("/containers", json=CREATE_BODY, cookies=cookie_for(db, admin))

    assert result.status_code == 409
    assert fake_lxd.calls == []


# a soft-deleted row keeps its name, but that name is free again as far as a new create is concerned
def test_a_soft_deleted_name_can_be_reused(client, db, fake_lxd):
    admin = make_user(db, "admin@example.com", role="admin")
    container = make_container(db, "web-01", admin["id"])
    db.execute("UPDATE containers SET deleted_at = datetime('now') WHERE id = ?", (container["id"],))
    db.commit()

    result = client.simulate_post("/containers", json=CREATE_BODY, cookies=cookie_for(db, admin))

    assert result.status_code == 201


def test_lxd_being_down_during_create_returns_503(client, db, fake_lxd, monkeypatch):
    admin = make_user(db, "admin@example.com", role="admin")

    def down():
        raise lxd_client.LXDUnavailable("socket missing")

    monkeypatch.setattr(lxd_client, "get_client", down)

    result = client.simulate_post("/containers", json=CREATE_BODY, cookies=cookie_for(db, admin))

    assert result.status_code == 503


def test_lxd_refusing_the_create_returns_400_not_500(client, db, fake_lxd, monkeypatch):
    admin = make_user(db, "admin@example.com", role="admin")

    def refuse(client_, spec):
        raise lxd_client.LXDOperationFailed("name already in use")

    monkeypatch.setattr(lxd_client, "create_instance", refuse)

    result = client.simulate_post("/containers", json=CREATE_BODY, cookies=cookie_for(db, admin))

    assert result.status_code == 400


# an instance lxd created but sqlite never recorded would be invisible to this app forever
def test_a_failed_row_write_deletes_the_instance_it_just_created(client, db, fake_lxd, monkeypatch):
    admin = make_user(db, "admin@example.com", role="admin")

    from app.db.repos import containers as containers_repo

    def explode(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(containers_repo, "create_in_transaction", explode)

    result = client.simulate_post("/containers", json=CREATE_BODY, cookies=cookie_for(db, admin))

    assert result.status_code == 500
    assert ("delete", "web-01") in fake_lxd.calls


@pytest.mark.parametrize("action", ["start", "stop", "restart", "freeze"])
def test_lifecycle_actions_reach_lxd_and_are_audited(client, db, fake_lxd, action):
    admin = make_user(db, "admin@example.com", role="admin")
    container = make_container(db, "web-01", admin["id"])

    result = client.simulate_patch(
        f"/containers/{container['id']}", json={"action": action}, cookies=cookie_for(db, admin)
    )

    assert result.status_code == 200
    assert ("action", "web-01", action) in fake_lxd.calls
    assert db.execute("SELECT 1 FROM audit_log WHERE action = 'container.action'").fetchone()


def test_an_unknown_action_is_rejected_before_it_reaches_lxd(client, db, fake_lxd, monkeypatch):
    admin = make_user(db, "admin@example.com", role="admin")
    container = make_container(db, "web-01", admin["id"])

    # the real run_action guards the verb, put it back so this asserts the guard and not the fake
    monkeypatch.setattr(lxd_client, "run_action", fake_lxd.real_run_action)

    result = client.simulate_patch(
        f"/containers/{container['id']}", json={"action": "destroy"}, cookies=cookie_for(db, admin)
    )

    assert result.status_code == 400


def test_changing_limits_updates_lxd_and_the_row(client, db, fake_lxd):
    admin = make_user(db, "admin@example.com", role="admin")
    container = make_container(db, "web-01", admin["id"])

    result = client.simulate_patch(
        f"/containers/{container['id']}",
        json={"limits": {"ram_mb": 1024, "cpu_cores": 2, "disk_gb": 10}},
        cookies=cookie_for(db, admin),
    )

    assert result.status_code == 200
    assert ("limits", "web-01", 1024, 2, 10) in fake_lxd.calls

    row = db.execute("SELECT * FROM containers WHERE id = ?", (container["id"],)).fetchone()
    assert (row["ram_mb"], row["cpu_cores"], row["disk_gb"]) == (1024, 2, 10)


def test_limits_beyond_the_host_are_rejected_on_update_too(client, db, fake_lxd):
    admin = make_user(db, "admin@example.com", role="admin")
    container = make_container(db, "web-01", admin["id"])

    result = client.simulate_patch(
        f"/containers/{container['id']}",
        json={"limits": {"ram_mb": 999999, "cpu_cores": 1, "disk_gb": 5}},
        cookies=cookie_for(db, admin),
    )

    assert result.status_code == 400


def test_sending_both_an_action_and_limits_is_rejected(client, db, fake_lxd):
    admin = make_user(db, "admin@example.com", role="admin")
    container = make_container(db, "web-01", admin["id"])

    result = client.simulate_patch(
        f"/containers/{container['id']}",
        json={"action": "start", "limits": {"ram_mb": 1024, "cpu_cores": 1, "disk_gb": 5}},
        cookies=cookie_for(db, admin),
    )

    assert result.status_code == 400


def test_delete_without_confirmation_is_refused(client, db, fake_lxd):
    admin = make_user(db, "admin@example.com", role="admin")
    container = make_container(db, "web-01", admin["id"])

    result = client.simulate_delete(f"/containers/{container['id']}", cookies=cookie_for(db, admin))

    assert result.status_code == 400
    assert fake_lxd.calls == []


def test_delete_is_soft_and_leaves_the_row_behind(client, db, fake_lxd):
    admin = make_user(db, "admin@example.com", role="admin")
    container = make_container(db, "web-01", admin["id"])

    result = client.simulate_delete(
        f"/containers/{container['id']}?confirm=true", cookies=cookie_for(db, admin)
    )

    assert result.status_code == 204
    assert ("delete", "web-01") in fake_lxd.calls

    row = db.execute("SELECT * FROM containers WHERE id = ?", (container["id"],)).fetchone()
    assert row is not None
    assert row["deleted_at"] is not None


def test_delete_confirmation_is_also_accepted_in_the_body(client, db, fake_lxd):
    admin = make_user(db, "admin@example.com", role="admin")
    container = make_container(db, "web-01", admin["id"])

    result = client.simulate_delete(
        f"/containers/{container['id']}", json={"confirm": True}, cookies=cookie_for(db, admin)
    )

    assert result.status_code == 204


# lxd and sqlite can disagree, and a container already gone from lxd must still stop showing up in the app
def test_delete_still_soft_deletes_when_lxd_no_longer_has_the_instance(
    client, db, fake_lxd, monkeypatch
):
    admin = make_user(db, "admin@example.com", role="admin")
    container = make_container(db, "web-01", admin["id"])

    def missing(client_, name):
        raise lxd_client.LXDNotFound("gone")

    monkeypatch.setattr(lxd_client, "delete_instance", missing)

    result = client.simulate_delete(
        f"/containers/{container['id']}?confirm=true", cookies=cookie_for(db, admin)
    )

    assert result.status_code == 204
    row = db.execute("SELECT * FROM containers WHERE id = ?", (container["id"],)).fetchone()
    assert row["deleted_at"] is not None


def test_deleting_writes_an_audit_row(client, db, fake_lxd):
    admin = make_user(db, "admin@example.com", role="admin")
    container = make_container(db, "web-01", admin["id"])

    client.simulate_delete(f"/containers/{container['id']}?confirm=true", cookies=cookie_for(db, admin))

    row = db.execute("SELECT * FROM audit_log WHERE action = 'container.delete'").fetchone()
    assert row["actor_user_id"] == admin["id"]


# an lxd create is slow enough for the collector to adopt the instance before the row is written, which used to
# lose the whole create to a unique violation on lxd_uuid
def test_a_create_claims_the_row_the_collector_already_adopted(client, db, fake_lxd, monkeypatch):
    admin = make_user(db, "admin@example.com", role="admin")

    real_create = lxd_client.create_instance

    def create_then_adopt(client_, spec):
        instance = real_create(client_, spec)

        # stands in for a collector tick landing while lxd is still working on the create, and it runs on the
        # worker thread the resource pushed the lxd call onto, so it needs a connection of its own
        adopter = get_connection()
        try:
            adopter.execute(
                "INSERT INTO containers (lxd_uuid, lxd_name, owner_user_id, ram_mb, cpu_cores, disk_gb, "
                "image, storage_pool, network, created_at) "
                "VALUES ('uuid-created', ?, NULL, 0, 0, 0, 'x', 'default', 'lxdbr0', datetime('now'))",
                (spec["name"],),
            )
            adopter.commit()
        finally:
            adopter.close()

        return instance

    monkeypatch.setattr(lxd_client, "create_instance", create_then_adopt)

    result = client.simulate_post("/containers", json=CREATE_BODY, cookies=cookie_for(db, admin))

    assert result.status_code == 201
    assert result.json["owner_user_id"] == admin["id"]
    assert result.json["limits"] == {"ram_mb": 512, "cpu_cores": 1, "disk_gb": 5}

    # exactly one row, the adopted one claimed rather than a duplicate beside it
    rows = db.execute(
        "SELECT owner_user_id, ram_mb, deleted_at FROM containers WHERE lxd_uuid = 'uuid-created'"
    ).fetchall()
    assert len(rows) == 1
    assert (rows[0]["owner_user_id"], rows[0]["ram_mb"], rows[0]["deleted_at"]) == (
        admin["id"],
        512,
        None,
    )
