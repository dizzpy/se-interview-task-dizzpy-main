import csv
import datetime
import json

from tinyflux import Point

from app.db.repos import metrics as metrics_repo
from app.tsdb import store
from tests.conftest import cookie_for, grant_access, make_container, make_user

SNAPSHOT = {"cpu_pct": 12.5, "mem_used_mb": 220, "state_code": 1}


def _write_points(count, resolution, uuid, minutes_apart=1, now=None):
    now = now or datetime.datetime.now(datetime.timezone.utc)
    db = store.open_db()
    points = [
        Point(
            time=now - datetime.timedelta(minutes=minutes_apart * index),
            tags={store.TAG_CONTAINER: uuid, store.TAG_RESOLUTION: resolution},
            fields={"cpu_pct": float(index), "mem_used_mb": 100.0},
        )
        for index in range(count)
    ]
    db.insert_multiple(points)
    db.close()


def test_metrics_latest_requires_a_session(client):
    assert client.simulate_get("/metrics/latest").status_code == 401


# the endpoint has to work on a fresh install, before the sprint 3 collector has ever run
def test_metrics_latest_returns_containers_with_null_metrics_when_nothing_is_collected(client, db):
    user = make_user(db, "user@example.com")
    make_container(db, "web-01", user["id"])

    result = client.simulate_get("/metrics/latest", cookies=cookie_for(db, user))

    assert result.status_code == 200
    assert result.json[0]["name"] == "web-01"
    assert result.json[0]["metrics"] is None
    assert result.json[0]["stale"] is True


def test_metrics_latest_reads_the_snapshot_table(client, db):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"])
    metrics_repo.upsert(db, container["id"], SNAPSHOT)

    result = client.simulate_get("/metrics/latest", cookies=cookie_for(db, user))

    assert result.json[0]["metrics"] == SNAPSHOT
    assert result.json[0]["stale"] is False


# a snapshot older than the poll interval is stale even if the collector never got to flag it, because it died
def test_an_old_snapshot_reads_as_stale_without_the_collector_flagging_it(client, db):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"])
    old = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=5)
    metrics_repo.upsert(db, container["id"], SNAPSHOT, collected_at=old.isoformat())

    result = client.simulate_get("/metrics/latest", cookies=cookie_for(db, user))

    assert result.json[0]["stale"] is True


def test_the_collector_stale_flag_is_respected(client, db):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"])
    metrics_repo.upsert(db, container["id"], SNAPSHOT)
    metrics_repo.mark_all_stale(db)

    result = client.simulate_get("/metrics/latest", cookies=cookie_for(db, user))

    assert result.json[0]["stale"] is True
    assert result.json[0]["metrics"] == SNAPSHOT


def test_metrics_latest_is_scoped_the_same_way_the_container_list_is(client, db):
    admin = make_user(db, "admin@example.com", role="admin")
    owner = make_user(db, "owner@example.com")
    guest = make_user(db, "guest@example.com")
    mine = make_container(db, "mine", owner["id"])
    make_container(db, "theirs", admin["id"])
    grant_access(db, mine["id"], guest["id"], admin["id"])

    result = client.simulate_get("/metrics/latest", cookies=cookie_for(db, guest))

    assert [row["name"] for row in result.json] == ["mine"]


def test_upsert_overwrites_rather_than_accumulating(db):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"])

    metrics_repo.upsert(db, container["id"], {"cpu_pct": 1})
    metrics_repo.upsert(db, container["id"], {"cpu_pct": 2})

    rows = db.execute("SELECT * FROM metrics_latest WHERE container_id = ?", (container["id"],)).fetchall()
    assert len(rows) == 1
    assert json.loads(rows[0]["snapshot_json"])["cpu_pct"] == 2


# the whole point of sprint 2 shipping this before the collector exists is that it degrades cleanly
def test_history_returns_an_empty_series_when_nothing_has_been_collected(client, db):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"])

    result = client.simulate_get(
        f"/containers/{container['id']}/history?range=1h", cookies=cookie_for(db, user)
    )

    assert result.status_code == 200
    assert result.json["points"] == []
    assert result.json["range"] == "1h"


def test_history_reads_points_written_for_that_container(client, db):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"], uuid="uuid-web-01")
    _write_points(10, store.RESOLUTION_RAW, "uuid-web-01")

    result = client.simulate_get(
        f"/containers/{container['id']}/history?range=1h", cookies=cookie_for(db, user)
    )

    assert len(result.json["points"]) == 10


def test_history_does_not_leak_another_containers_points(client, db):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"], uuid="uuid-web-01")
    _write_points(5, store.RESOLUTION_RAW, "uuid-other")

    result = client.simulate_get(
        f"/containers/{container['id']}/history?range=1h", cookies=cookie_for(db, user)
    )

    assert result.json["points"] == []


# answers Q9, a 24h request must not return 8640 raw points just because the client asked for a day
def test_a_24h_request_is_served_at_5m_resolution(client, db):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"], uuid="uuid-web-01")
    _write_points(50, store.RESOLUTION_RAW, "uuid-web-01")
    _write_points(20, store.RESOLUTION_5M, "uuid-web-01", minutes_apart=5)

    result = client.simulate_get(
        f"/containers/{container['id']}/history?range=24h", cookies=cookie_for(db, user)
    )

    assert result.json["resolution"] == store.RESOLUTION_5M
    assert len(result.json["points"]) == 20


def test_the_point_cap_holds_even_if_the_tsdb_has_more(db, monkeypatch):
    _write_points(900, store.RESOLUTION_RAW, "uuid-web-01", minutes_apart=0)

    points = store.read_history("uuid-web-01", "1h")

    assert len(points) <= store.MAX_POINTS


def test_points_outside_the_window_are_not_returned(db):
    now = datetime.datetime.now(datetime.timezone.utc)
    old = now - datetime.timedelta(hours=48)
    _write_points(5, store.RESOLUTION_RAW, "uuid-web-01", minutes_apart=1, now=old)

    assert store.read_history("uuid-web-01", "1h") == []


def test_points_come_back_in_time_order(db):
    _write_points(10, store.RESOLUTION_RAW, "uuid-web-01")

    points = store.read_history("uuid-web-01", "1h")
    times = [point["time"] for point in points]

    assert times == sorted(times)


def test_an_unsupported_range_is_rejected(client, db):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"])

    result = client.simulate_get(
        f"/containers/{container['id']}/history?range=7d", cookies=cookie_for(db, user)
    )

    assert result.status_code == 400


def test_a_client_can_ask_for_fewer_points(client, db):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"], uuid="uuid-web-01")
    _write_points(40, store.RESOLUTION_RAW, "uuid-web-01")

    result = client.simulate_get(
        f"/containers/{container['id']}/history?range=1h&limit=10", cookies=cookie_for(db, user)
    )

    assert result.json["limit"] == 10
    assert len(result.json["points"]) <= 10


# the cap is the server's decision, a client asking for ten thousand points still gets at most MAX_POINTS
def test_a_client_cannot_raise_the_point_cap(client, db):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"], uuid="uuid-web-01")

    result = client.simulate_get(
        f"/containers/{container['id']}/history?range=1h&limit=10000", cookies=cookie_for(db, user)
    )

    assert result.json["limit"] == store.MAX_POINTS


# the collector rewrites the tinyflux file in place during retention, a read landing mid-rewrite must not 500
def test_a_read_landing_mid_rewrite_degrades_to_an_empty_series(client, db, monkeypatch):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"], uuid="uuid-web-01")
    _write_points(5, store.RESOLUTION_RAW, "uuid-web-01")

    class TornFile:
        def search(self, query):
            raise csv.Error("new-line character seen in unquoted field")

        def close(self):
            pass

    monkeypatch.setattr(store, "open_db", lambda: TornFile())
    monkeypatch.setattr(store.time, "sleep", lambda seconds: None)

    result = client.simulate_get(
        f"/containers/{container['id']}/history?range=1h", cookies=cookie_for(db, user)
    )

    assert result.status_code == 200
    assert result.json["points"] == []


def test_a_read_that_succeeds_on_the_retry_still_returns_its_points(db, monkeypatch):
    _write_points(5, store.RESOLUTION_RAW, "uuid-web-01")
    real_open_db = store.open_db
    attempts = []

    def flaky_open_db():
        attempts.append(1)
        if len(attempts) == 1:
            raise_on_search = real_open_db()
            raise_on_search.search = lambda query: (_ for _ in ()).throw(csv.Error("torn"))
            return raise_on_search
        return real_open_db()

    monkeypatch.setattr(store, "open_db", flaky_open_db)
    monkeypatch.setattr(store.time, "sleep", lambda seconds: None)

    assert len(store.read_history("uuid-web-01", "1h")) == 5


def test_a_nonsense_limit_falls_back_to_the_cap():
    assert store.effective_limit(0) == store.MAX_POINTS
    assert store.effective_limit(-5) == store.MAX_POINTS
    assert store.effective_limit(None) == store.MAX_POINTS


def test_history_on_a_container_that_does_not_exist_is_404(client, db):
    user = make_user(db, "user@example.com")

    result = client.simulate_get("/containers/999/history", cookies=cookie_for(db, user))

    assert result.status_code == 404
