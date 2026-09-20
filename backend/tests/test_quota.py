import asyncio
import threading
import types

import falcon.testing
import pytest

from app.db.repos import containers as containers_repo
from app.services import lxd_client, quota
from tests.conftest import CAPACITY, cookie_for, make_container, make_user

SPEC = {"name": "web-01", "ram_mb": 512, "cpu_cores": 1, "disk_gb": 5}

CREATE_BODY = {
    "name": "web-01",
    "image": "ubuntu/22.04",
    "ram_mb": 1024,
    "cpu_cores": 1,
    "disk_gb": 5,
}


class FakeInstance:
    def __init__(self, name):
        self.name = name
        self.expanded_config = {"volatile.uuid": f"uuid-{name}"}


# a barrier in create_instance holds both racing requests until each has passed the cheap pre-check
@pytest.fixture
def fake_lxd(monkeypatch):
    calls = []
    barrier = types.SimpleNamespace(gate=None)

    def create_instance(client, spec):
        if barrier.gate is not None:
            barrier.gate.wait(timeout=5)
        calls.append(("create", spec["name"]))
        return FakeInstance(spec["name"])

    monkeypatch.setattr(lxd_client, "get_client", lambda: object())
    monkeypatch.setattr(lxd_client, "host_capacity", lambda client: CAPACITY)
    monkeypatch.setattr(lxd_client, "create_instance", create_instance)
    monkeypatch.setattr(
        lxd_client, "update_limits", lambda *args: calls.append(("limits", *args[1:]))
    )
    monkeypatch.setattr(
        lxd_client, "delete_instance", lambda client, name: calls.append(("delete", name))
    )

    return types.SimpleNamespace(calls=calls, barrier=barrier)


def test_remaining_is_the_quota_minus_what_is_already_allocated(db):
    user = make_user(db, "user@example.com", ram_mb=2048, cpu_cores=4, disk_gb=20)
    make_container(db, "web-01", user["id"], ram_mb=512, cpu_cores=1, disk_gb=5)

    assert quota.remaining(db, user) == {"ram_mb": 1536, "cpu_cores": 3, "disk_gb": 15}


# quota measures allocated, not used, so stopping a container frees nothing
def test_a_soft_deleted_container_stops_counting_but_a_stopped_one_does_not(db):
    user = make_user(db, "user@example.com", ram_mb=2048, cpu_cores=4, disk_gb=20)
    container = make_container(db, "web-01", user["id"], ram_mb=512, cpu_cores=1, disk_gb=5)

    containers_repo.soft_delete(db, container["id"])

    assert quota.remaining(db, user)["ram_mb"] == 2048


# resizing must not charge the container's current allocation twice, or every raise would look over budget
def test_the_container_being_resized_drops_out_of_its_own_owners_total(db):
    user = make_user(db, "user@example.com", ram_mb=1024, cpu_cores=4, disk_gb=20)
    container = make_container(db, "web-01", user["id"], ram_mb=1024, cpu_cores=1, disk_gb=5)

    assert quota.remaining(db, user)["ram_mb"] == 0
    assert quota.remaining(db, user, exclude_container_id=container["id"])["ram_mb"] == 1024


def test_check_raises_with_the_numbers_that_did_not_fit(db):
    user = make_user(db, "user@example.com", ram_mb=256, cpu_cores=4, disk_gb=20)

    with pytest.raises(quota.QuotaExceeded) as excinfo:
        quota.check(db, user, SPEC)

    payload = excinfo.value.payload()
    assert payload["error"] == "quota_exceeded"
    assert payload["exceeded"] == ["ram_mb"]
    assert payload["remaining_ram_mb"] == 256
    assert payload["requested_ram_mb"] == 512


def test_an_admin_is_not_metered(db):
    admin = make_user(db, "admin@example.com", role="admin", ram_mb=0, cpu_cores=0, disk_gb=0)

    quota.check(db, admin, SPEC)


def test_a_user_with_no_quota_can_allocate_nothing(db):
    user = make_user(db, "user@example.com", ram_mb=0, cpu_cores=0, disk_gb=0)

    with pytest.raises(quota.QuotaExceeded):
        quota.check(db, user, SPEC)


# an admin creates on behalf of a user, so the budget spent is the owner's and never the admin's exemption
def test_creating_within_the_owners_quota_succeeds(client, db, fake_lxd):
    admin = make_user(db, "admin@example.com", role="admin")
    owner = make_user(db, "owner@example.com", ram_mb=1024, cpu_cores=2, disk_gb=10)

    result = client.simulate_post(
        "/containers",
        json=dict(CREATE_BODY, owner_user_id=owner["id"]),
        cookies=cookie_for(db, admin),
    )

    assert result.status_code == 201
    assert result.json["owner_user_id"] == owner["id"]


# an omitted owner falls back to the caller, who is an exempt admin, so nothing is metered
def test_creating_without_an_owner_charges_nobody(client, db, fake_lxd):
    admin = make_user(db, "admin@example.com", role="admin", ram_mb=0, cpu_cores=0, disk_gb=0)

    result = client.simulate_post("/containers", json=CREATE_BODY, cookies=cookie_for(db, admin))

    assert result.status_code == 201
    assert result.json["owner_user_id"] == admin["id"]


def test_an_unknown_owner_is_a_404(client, db, fake_lxd):
    admin = make_user(db, "admin@example.com", role="admin")

    result = client.simulate_post(
        "/containers", json=dict(CREATE_BODY, owner_user_id=999), cookies=cookie_for(db, admin)
    )

    assert result.status_code == 404
    assert fake_lxd.calls == []


def test_a_revoked_owner_is_refused(client, db, fake_lxd):
    admin = make_user(db, "admin@example.com", role="admin")
    revoked = make_user(db, "revoked@example.com", status="revoked")

    result = client.simulate_post(
        "/containers",
        json=dict(CREATE_BODY, owner_user_id=revoked["id"]),
        cookies=cookie_for(db, admin),
    )

    assert result.status_code == 409
    assert fake_lxd.calls == []


def test_creating_over_quota_returns_409_with_the_real_remaining_budget(client, db, fake_lxd):
    admin = make_user(db, "admin@example.com", role="admin")
    owner = make_user(db, "owner@example.com", ram_mb=512, cpu_cores=2, disk_gb=10)

    result = client.simulate_post(
        "/containers",
        json=dict(CREATE_BODY, owner_user_id=owner["id"]),
        cookies=cookie_for(db, admin),
    )

    assert result.status_code == 409
    assert result.json["error"] == "quota_exceeded"
    assert result.json["remaining_ram_mb"] == 512
    assert result.json["requested_ram_mb"] == 1024


# the pre-check exists so a hopeless request never creates and destroys a real container
def test_an_over_quota_create_never_reaches_lxd(client, db, fake_lxd):
    admin = make_user(db, "admin@example.com", role="admin")
    owner = make_user(db, "owner@example.com", ram_mb=0, cpu_cores=0, disk_gb=0)

    client.simulate_post(
        "/containers",
        json=dict(CREATE_BODY, owner_user_id=owner["id"]),
        cookies=cookie_for(db, admin),
    )

    assert fake_lxd.calls == []


def test_a_second_container_that_crosses_the_boundary_is_refused(client, db, fake_lxd):
    admin = make_user(db, "admin@example.com", role="admin")
    owner = make_user(db, "owner@example.com", ram_mb=1536, cpu_cores=4, disk_gb=20)
    cookies = cookie_for(db, admin)
    body = dict(CREATE_BODY, owner_user_id=owner["id"])

    first = client.simulate_post("/containers", json=body, cookies=cookies)
    second = client.simulate_post("/containers", json=dict(body, name="web-02"), cookies=cookies)

    assert (first.status_code, second.status_code) == (201, 409)
    assert second.json["remaining_ram_mb"] == 512


def test_raising_limits_beyond_quota_is_refused(client, db, fake_lxd):
    admin = make_user(db, "admin@example.com", role="admin")
    owner = make_user(db, "owner@example.com", ram_mb=1024, cpu_cores=4, disk_gb=20)
    container = make_container(db, "web-01", owner["id"], ram_mb=512, cpu_cores=1, disk_gb=5)

    result = client.simulate_patch(
        f"/containers/{container['id']}",
        json={"limits": {"ram_mb": 2048, "cpu_cores": 1, "disk_gb": 5}},
        cookies=cookie_for(db, admin),
    )

    assert result.status_code == 409
    assert result.json["remaining_ram_mb"] == 1024

    row = containers_repo.get_by_id(db, container["id"])
    assert row["ram_mb"] == 512


def test_raising_limits_within_quota_is_allowed(client, db, fake_lxd):
    admin = make_user(db, "admin@example.com", role="admin")
    owner = make_user(db, "owner@example.com", ram_mb=1024, cpu_cores=4, disk_gb=20)
    container = make_container(db, "web-01", owner["id"], ram_mb=512, cpu_cores=1, disk_gb=5)

    result = client.simulate_patch(
        f"/containers/{container['id']}",
        json={"limits": {"ram_mb": 1024, "cpu_cores": 1, "disk_gb": 5}},
        cookies=cookie_for(db, admin),
    )

    assert result.status_code == 200
    assert containers_repo.get_by_id(db, container["id"])["ram_mb"] == 1024


# an admin resizing someone else's container spends the owner's budget, not their own exemption
def test_an_admin_resizing_a_users_container_still_spends_the_owners_quota(client, db, fake_lxd):
    admin = make_user(db, "admin@example.com", role="admin")
    owner = make_user(db, "owner@example.com", ram_mb=1024, cpu_cores=4, disk_gb=20)
    container = make_container(db, "web-01", owner["id"], ram_mb=512, cpu_cores=1, disk_gb=5)

    result = client.simulate_patch(
        f"/containers/{container['id']}",
        json={"limits": {"ram_mb": 2048, "cpu_cores": 1, "disk_gb": 5}},
        cookies=cookie_for(db, admin),
    )

    assert result.status_code == 409


# a container adopted from outside the app has no owner, so there is no budget to charge the change to
def test_an_unowned_container_can_be_resized(client, db, fake_lxd):
    admin = make_user(db, "admin@example.com", role="admin")
    container = make_container(db, "orphan", None, ram_mb=512, cpu_cores=1, disk_gb=5)

    result = client.simulate_patch(
        f"/containers/{container['id']}",
        json={"limits": {"ram_mb": 2048, "cpu_cores": 1, "disk_gb": 5}},
        cookies=cookie_for(db, admin),
    )

    assert result.status_code == 200


# a failed lxd update must not leave sqlite claiming a limit the container does not have
def test_the_row_is_restored_when_lxd_refuses_the_limit_change(client, db, fake_lxd, monkeypatch):
    admin = make_user(db, "admin@example.com", role="admin")
    owner = make_user(db, "owner@example.com", ram_mb=4096, cpu_cores=4, disk_gb=20)
    container = make_container(db, "web-01", owner["id"], ram_mb=512, cpu_cores=1, disk_gb=5)

    def refuse(*args):
        raise lxd_client.LXDOperationFailed("invalid limit")

    monkeypatch.setattr(lxd_client, "update_limits", refuse)

    result = client.simulate_patch(
        f"/containers/{container['id']}",
        json={"limits": {"ram_mb": 1024, "cpu_cores": 1, "disk_gb": 5}},
        cookies=cookie_for(db, admin),
    )

    assert result.status_code == 400
    assert containers_repo.get_by_id(db, container["id"])["ram_mb"] == 512


# sequential calls cannot expose the race, both requests have to be in flight at the same time
async def _race_two_creates(cookies, owner_id):
    from app.main import app

    body = dict(CREATE_BODY, owner_user_id=owner_id)

    async with falcon.testing.ASGIConductor(app) as conductor:
        return await asyncio.gather(
            conductor.simulate_post("/containers", json=dict(body, name="race-a"), cookies=cookies),
            conductor.simulate_post("/containers", json=dict(body, name="race-b"), cookies=cookies),
        )


def test_two_concurrent_creates_that_together_exceed_quota_leave_exactly_one_winner(
    client, db, fake_lxd, event_loop
):
    # room for exactly one of the two 1024 MB containers, so a lost race would show up as two successes
    admin = make_user(db, "admin@example.com", role="admin")
    owner = make_user(db, "owner@example.com", ram_mb=1024, cpu_cores=4, disk_gb=20)
    fake_lxd.barrier.gate = threading.Barrier(2)

    results = event_loop.run_until_complete(
        _race_two_creates(cookie_for(db, admin), owner["id"])
    )
    codes = sorted(result.status_code for result in results)

    assert codes == [201, 409]

    rows = db.execute("SELECT lxd_name FROM containers WHERE deleted_at IS NULL").fetchall()
    assert len(rows) == 1

    # both requests reached lxd, so the loser's instance has to have been cleaned up again
    assert len([call for call in fake_lxd.calls if call[0] == "create"]) == 2
    assert len([call for call in fake_lxd.calls if call[0] == "delete"]) == 1


def test_the_loser_of_the_race_gets_a_clean_409_and_not_a_500(client, db, fake_lxd, event_loop):
    admin = make_user(db, "admin@example.com", role="admin")
    owner = make_user(db, "owner@example.com", ram_mb=1024, cpu_cores=4, disk_gb=20)
    fake_lxd.barrier.gate = threading.Barrier(2)

    results = event_loop.run_until_complete(
        _race_two_creates(cookie_for(db, admin), owner["id"])
    )
    loser = next(result for result in results if result.status_code == 409)

    assert loser.json["error"] == "quota_exceeded"
    assert loser.json["remaining_ram_mb"] == 0
    assert loser.json["requested_ram_mb"] == 1024
