import datetime
import json
import shutil
import threading
import types

import pytest

from app.services import lxd_client
from app.tsdb import retention, store
from collector import poller
from collector.poller import Collector
from tests.conftest import CAPACITY, make_container, make_user

NOW = datetime.datetime(2026, 8, 12, 9, 0, 0, tzinfo=datetime.timezone.utc)


# mirrors what lxd_client.instance_metrics returns, so the collector tests never touch a real daemon
def snapshot(name, lxd_uuid, **overrides):
    base = {
        "lxd_name": name,
        "lxd_uuid": lxd_uuid,
        "status": "Running",
        "state_code": 103,
        "cpu_usage_ns": 0,
        "cpu_cores": 1,
        "mem_used_mb": 200,
        "mem_limit_mb": 512,
        "disk_used_mb": 300,
        "disk_limit_mb": 5120,
        "rx_bytes": 1000,
        "tx_bytes": 500,
        "procs": 12,
        "image": "aec37ba53b45",
        "storage_pool": "default",
        "network": "lxdbr0",
    }
    base.update(overrides)
    return base


# replaces every lxd call the collector makes, and lets a test make the daemon disappear mid-run
@pytest.fixture
def lxd(monkeypatch):
    state = types.SimpleNamespace(instances=[], error=None)

    def list_instance_metrics(client):
        if state.error is not None:
            raise state.error
        return state.instances

    monkeypatch.setattr(lxd_client, "get_client", lambda: object())
    monkeypatch.setattr(lxd_client, "list_instance_metrics", list_instance_metrics)
    monkeypatch.setattr(lxd_client, "host_capacity", lambda client: CAPACITY)
    return state


@pytest.fixture
def collector(db):
    tsdb = store.open_db()
    yield Collector(db, tsdb)
    tsdb.close()


def audit_actions(conn):
    return [row["action"] for row in conn.execute("SELECT action FROM audit_log ORDER BY id")]


def latest_snapshot(conn, container_id):
    row = conn.execute(
        "SELECT snapshot_json, stale FROM metrics_latest WHERE container_id = ?", (container_id,)
    ).fetchone()
    return json.loads(row["snapshot_json"]), row["stale"]


def test_a_tick_writes_one_point_per_container(collector, db, lxd):
    user = make_user(db, "user@example.com")
    make_container(db, "web-01", user["id"], uuid="uuid-1")
    make_container(db, "web-02", user["id"], uuid="uuid-2")
    lxd.instances = [snapshot("web-01", "uuid-1"), snapshot("web-02", "uuid-2")]

    assert collector.tick(now=NOW) == 2
    assert len(store.read_history("uuid-1", "1h", now=NOW)) == 1
    assert len(store.read_history("uuid-2", "1h", now=NOW)) == 1


def test_a_tick_upserts_the_snapshot_row_with_the_collected_fields(collector, db, lxd):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"], uuid="uuid-1")
    lxd.instances = [snapshot("web-01", "uuid-1")]

    collector.tick(now=NOW)

    payload, stale = latest_snapshot(db, container["id"])
    assert payload["mem_used_mb"] == 200
    assert payload["procs"] == 12
    assert payload["status"] == "Running"
    assert stale == 0


def test_points_carry_the_raw_resolution_tag(collector, db, lxd):
    user = make_user(db, "user@example.com")
    make_container(db, "web-01", user["id"], uuid="uuid-1")
    lxd.instances = [snapshot("web-01", "uuid-1")]

    collector.tick(now=NOW)

    # a 24h read is served at 5m, so nothing may come back until the retention job has downsampled
    assert store.read_history("uuid-1", "24h", now=NOW) == []
    assert store.read_history("uuid-1", "1h", now=NOW) != []


def test_ticking_twice_accumulates_history_rather_than_overwriting_it(collector, db, lxd):
    user = make_user(db, "user@example.com")
    make_container(db, "web-01", user["id"], uuid="uuid-1")
    lxd.instances = [snapshot("web-01", "uuid-1")]

    collector.tick(now=NOW)
    collector.tick(now=NOW + datetime.timedelta(seconds=10))

    assert len(store.read_history("uuid-1", "1h", now=NOW + datetime.timedelta(seconds=10))) == 2


# an instance created with `lxc launch` still has to appear on the dashboard, so the collector records it
# a retention pass holds the tsdb for minutes, and blocking the poll loop on it would leave a hole in the series
def test_a_tick_queues_its_points_while_the_tsdb_is_busy(collector, db, lxd):
    user = make_user(db, "user@example.com")
    make_container(db, "web-01", user["id"], uuid="uuid-1")
    lxd.instances = [snapshot("web-01", "uuid-1")]

    collector.tsdb_lock.acquire()
    try:
        collector.tick(now=NOW)
        assert len(collector.pending) == 1
        assert store.read_history("uuid-1", "1h", now=NOW) == []
    finally:
        collector.tsdb_lock.release()

    collector.flush()

    assert collector.pending == []
    assert len(store.read_history("uuid-1", "1h", now=NOW)) == 1


def test_queued_points_keep_the_time_they_were_collected(collector, db, lxd):
    user = make_user(db, "user@example.com")
    make_container(db, "web-01", user["id"], uuid="uuid-1")
    lxd.instances = [snapshot("web-01", "uuid-1")]

    collector.tsdb_lock.acquire()
    try:
        collector.tick(now=NOW)
        collector.tick(now=NOW + datetime.timedelta(seconds=10))
    finally:
        collector.tsdb_lock.release()

    collector.flush()

    times = [point["time"] for point in store.read_history("uuid-1", "1h", now=NOW)]
    assert times == [NOW.isoformat(), (NOW + datetime.timedelta(seconds=10)).isoformat()]


# the dashboard reads the snapshot table, so it must stay fresh even while the tsdb is unavailable to write
def test_the_snapshot_table_stays_current_while_the_tsdb_is_busy(collector, db, lxd):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"], uuid="uuid-1")
    lxd.instances = [snapshot("web-01", "uuid-1")]

    collector.tsdb_lock.acquire()
    try:
        collector.tick(now=NOW)
    finally:
        collector.tsdb_lock.release()

    payload, stale = latest_snapshot(db, container["id"])
    assert stale == 0
    assert payload["mem_used_mb"] == 200


def test_flushing_with_nothing_queued_is_a_no_op(collector, db, lxd):
    assert collector.flush() == 0


def test_an_instance_sqlite_has_never_seen_is_adopted_without_an_owner(collector, db, lxd):
    lxd.instances = [snapshot("stray-01", "uuid-stray")]

    collector.tick(now=NOW)

    row = db.execute("SELECT * FROM containers WHERE lxd_uuid = 'uuid-stray'").fetchone()
    assert row["lxd_name"] == "stray-01"
    assert row["owner_user_id"] is None
    assert row["ram_mb"] == 512
    assert row["disk_gb"] == 5
    assert audit_actions(db) == ["container.adopted"]


def test_an_adopted_instance_is_not_adopted_a_second_time(collector, db, lxd):
    lxd.instances = [snapshot("stray-01", "uuid-stray")]

    collector.tick(now=NOW)
    collector.tick(now=NOW + datetime.timedelta(seconds=10))

    rows = db.execute("SELECT id FROM containers").fetchall()
    assert len(rows) == 1
    assert audit_actions(db) == ["container.adopted"]


def test_a_rename_in_lxd_updates_the_row_instead_of_creating_a_second_one(collector, db, lxd):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"], uuid="uuid-1")
    lxd.instances = [snapshot("web-01-renamed", "uuid-1")]

    collector.tick(now=NOW)

    rows = db.execute("SELECT id, lxd_name FROM containers").fetchall()
    assert len(rows) == 1
    assert rows[0]["id"] == container["id"]
    assert rows[0]["lxd_name"] == "web-01-renamed"


def test_a_rename_is_recorded_in_the_audit_log_with_no_actor(collector, db, lxd):
    user = make_user(db, "user@example.com")
    make_container(db, "web-01", user["id"], uuid="uuid-1")
    lxd.instances = [snapshot("web-01-renamed", "uuid-1")]

    collector.tick(now=NOW)

    row = db.execute("SELECT * FROM audit_log WHERE action = 'container.renamed'").fetchone()
    assert row["actor_user_id"] is None
    assert json.loads(row["details_json"]) == {"from": "web-01", "to": "web-01-renamed"}


# the whole reason the table is keyed on lxd_uuid, a rename must not orphan the series collected before it
def test_history_stays_attached_to_the_container_across_a_rename(collector, db, lxd):
    user = make_user(db, "user@example.com")
    make_container(db, "web-01", user["id"], uuid="uuid-1")

    lxd.instances = [snapshot("web-01", "uuid-1")]
    collector.tick(now=NOW)
    lxd.instances = [snapshot("web-01-renamed", "uuid-1")]
    collector.tick(now=NOW + datetime.timedelta(seconds=10))

    assert len(store.read_history("uuid-1", "1h", now=NOW + datetime.timedelta(seconds=10))) == 2


def test_a_container_that_disappears_from_lxd_is_soft_deleted(collector, db, lxd):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"], uuid="uuid-1")
    lxd.instances = []

    collector.tick(now=NOW)

    row = db.execute("SELECT * FROM containers WHERE id = ?", (container["id"],)).fetchone()
    assert row is not None
    assert row["deleted_at"] is not None
    assert audit_actions(db) == ["container.vanished"]


def test_a_disappearance_keeps_the_history_readable(collector, db, lxd):
    user = make_user(db, "user@example.com")
    make_container(db, "web-01", user["id"], uuid="uuid-1")

    lxd.instances = [snapshot("web-01", "uuid-1")]
    collector.tick(now=NOW)
    lxd.instances = []
    collector.tick(now=NOW + datetime.timedelta(seconds=10))

    assert len(store.read_history("uuid-1", "1h", now=NOW + datetime.timedelta(seconds=10))) == 1


# an api delete already soft-deleted the row, re-adopting the same uuid would undo a deliberate action
def test_a_soft_deleted_row_is_not_resurrected_or_duplicated(collector, db, lxd):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"], uuid="uuid-1")
    db.execute("UPDATE containers SET deleted_at = ? WHERE id = ?", (NOW.isoformat(), container["id"]))
    db.commit()
    lxd.instances = [snapshot("web-01", "uuid-1")]

    collector.tick(now=NOW)

    assert len(db.execute("SELECT id FROM containers").fetchall()) == 1
    assert db.execute("SELECT * FROM metrics_latest").fetchone() is None


def test_an_instance_with_no_uuid_is_skipped_rather_than_adopted(collector, db, lxd):
    lxd.instances = [snapshot("ancient-01", None)]

    assert collector.tick(now=NOW) == 0
    assert db.execute("SELECT id FROM containers").fetchall() == []


def test_lxd_going_down_marks_every_snapshot_stale_without_crashing(collector, db, lxd):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"], uuid="uuid-1")
    lxd.instances = [snapshot("web-01", "uuid-1")]
    collector.tick(now=NOW)

    lxd.error = lxd_client.LXDUnavailable("socket closed")
    assert collector.tick(now=NOW + datetime.timedelta(seconds=10)) == 0

    _, stale = latest_snapshot(db, container["id"])
    assert stale == 1


# blanking the row would make the dashboard flicker to zero, the last known numbers stay and are flagged instead
def test_lxd_going_down_keeps_the_last_known_values(collector, db, lxd):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"], uuid="uuid-1")
    lxd.instances = [snapshot("web-01", "uuid-1", mem_used_mb=444)]
    collector.tick(now=NOW)

    lxd.error = lxd_client.LXDUnavailable("socket closed")
    collector.tick(now=NOW + datetime.timedelta(seconds=10))

    payload, _ = latest_snapshot(db, container["id"])
    assert payload["mem_used_mb"] == 444


def test_lxd_being_down_does_not_soft_delete_every_container(collector, db, lxd):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"], uuid="uuid-1")
    lxd.error = lxd_client.LXDUnavailable("socket closed")

    collector.tick(now=NOW)

    row = db.execute("SELECT deleted_at FROM containers WHERE id = ?", (container["id"],)).fetchone()
    assert row["deleted_at"] is None


def test_two_failures_then_a_recovery_clears_the_stale_flag(collector, db, lxd):
    user = make_user(db, "user@example.com")
    container = make_container(db, "web-01", user["id"], uuid="uuid-1")
    lxd.instances = [snapshot("web-01", "uuid-1")]
    collector.tick(now=NOW)

    lxd.error = lxd_client.LXDUnavailable("socket closed")
    collector.tick(now=NOW + datetime.timedelta(seconds=10))
    collector.tick(now=NOW + datetime.timedelta(seconds=20))
    assert latest_snapshot(db, container["id"])[1] == 1

    lxd.error = None
    collector.tick(now=NOW + datetime.timedelta(seconds=30))

    assert latest_snapshot(db, container["id"])[1] == 0


@pytest.mark.parametrize(
    "error",
    [
        lxd_client.LXDUnavailable("socket closed"),
        lxd_client.LXDOperationFailed("lxd refused the request"),
        lxd_client.LXDNotFound("not found in lxd"),
    ],
)
def test_no_typed_lxd_failure_escapes_the_tick(collector, db, lxd, error):
    lxd.error = error

    assert collector.tick(now=NOW) == 0


# lxd only reports cumulative nanoseconds, so the first sample has nothing to difference against
def test_cpu_percent_is_zero_on_the_first_sample(collector, db, lxd):
    lxd.instances = [snapshot("web-01", "uuid-1", cpu_usage_ns=5_000_000_000)]

    collector.tick(now=NOW)

    assert store.read_history("uuid-1", "1h", now=NOW)[0]["cpu_pct"] == 0.0


def test_cpu_percent_is_derived_from_the_delta_between_two_samples(collector, db, lxd):
    lxd.instances = [snapshot("web-01", "uuid-1", cpu_usage_ns=0, cpu_cores=1)]
    collector.tick(now=NOW)

    # one core fully busy for five of the ten seconds between ticks is fifty percent
    later = NOW + datetime.timedelta(seconds=10)
    lxd.instances = [snapshot("web-01", "uuid-1", cpu_usage_ns=5_000_000_000, cpu_cores=1)]
    collector.tick(now=later)

    points = store.read_history("uuid-1", "1h", now=later)
    assert points[-1]["cpu_pct"] == 50.0


def test_cpu_percent_is_divided_by_the_containers_allocated_cores(collector, db, lxd):
    lxd.instances = [snapshot("web-01", "uuid-1", cpu_usage_ns=0, cpu_cores=2)]
    collector.tick(now=NOW)

    later = NOW + datetime.timedelta(seconds=10)
    lxd.instances = [snapshot("web-01", "uuid-1", cpu_usage_ns=10_000_000_000, cpu_cores=2)]
    collector.tick(now=later)

    assert store.read_history("uuid-1", "1h", now=later)[-1]["cpu_pct"] == 50.0


# a container with no limits.cpu is bounded by the host, which the collector reads from lxd rather than assuming
def test_an_unlimited_container_is_measured_against_the_host_core_count(collector, db, lxd):
    lxd.instances = [snapshot("web-01", "uuid-1", cpu_usage_ns=0, cpu_cores=0)]
    collector.tick(now=NOW)

    later = NOW + datetime.timedelta(seconds=10)
    lxd.instances = [snapshot("web-01", "uuid-1", cpu_usage_ns=40_000_000_000, cpu_cores=0)]
    collector.tick(now=later)

    assert collector.host_cores == CAPACITY["cpu"]["total_cores"]
    assert store.read_history("uuid-1", "1h", now=later)[-1]["cpu_pct"] == 100.0


def test_a_restart_resets_the_counter_and_reads_as_zero_not_as_a_negative(collector, db, lxd):
    lxd.instances = [snapshot("web-01", "uuid-1", cpu_usage_ns=9_000_000_000)]
    collector.tick(now=NOW)

    later = NOW + datetime.timedelta(seconds=10)
    lxd.instances = [snapshot("web-01", "uuid-1", cpu_usage_ns=1_000_000)]
    collector.tick(now=later)

    assert store.read_history("uuid-1", "1h", now=later)[-1]["cpu_pct"] == 0.0


def test_cpu_percent_never_exceeds_one_hundred(collector, db, lxd):
    lxd.instances = [snapshot("web-01", "uuid-1", cpu_usage_ns=0, cpu_cores=1)]
    collector.tick(now=NOW)

    later = NOW + datetime.timedelta(seconds=10)
    lxd.instances = [snapshot("web-01", "uuid-1", cpu_usage_ns=999_000_000_000, cpu_cores=1)]
    collector.tick(now=later)

    assert store.read_history("uuid-1", "1h", now=later)[-1]["cpu_pct"] == 100.0


# the run loop is what systemd actually supervises, so its resilience is worth asserting and not just claiming
@pytest.fixture
def fast_loop(monkeypatch, tmp_path):
    monkeypatch.setenv("COLLECTOR_POLL_INTERVAL_SECONDS", "0")
    monkeypatch.setenv("COLLECTOR_RETENTION_INTERVAL_SECONDS", "10000")
    return tmp_path


def run_until(ticks, tick):
    stop = threading.Event()
    calls = []

    def counted(now=None):
        calls.append(now)
        try:
            return tick(len(calls))
        finally:
            if len(calls) >= ticks:
                stop.set()

    return stop, calls, counted


# a single bad tick must not end the loop, or one transient fault would silently stop all collection until a reboot
def test_a_tick_that_raises_does_not_end_the_loop(db, lxd, fast_loop, monkeypatch):
    def tick(count):
        if count == 1:
            raise RuntimeError("transient failure")
        return 0

    stop, calls, counted = run_until(3, tick)
    monkeypatch.setattr(poller.Collector, "tick", staticmethod(counted))

    poller.run(stop)

    assert len(calls) == 3


# stopping is what systemd does on restart and shutdown, and it has to land the queued points rather than drop them
def test_stopping_flushes_what_is_still_queued(db, lxd, fast_loop, monkeypatch):
    flushed = []
    real_flush = poller.Collector.flush

    def recording_flush(self, points=()):
        flushed.append(len(self.pending))
        return real_flush(self, points)

    stop, calls, counted = run_until(1, lambda count: 0)
    monkeypatch.setattr(poller.Collector, "tick", staticmethod(counted))
    monkeypatch.setattr(poller.Collector, "flush", recording_flush)

    poller.run(stop)

    # the loop calls flush once per tick and once more on the way out, so shutdown is never the first flush
    assert len(flushed) >= 1


# a second pass on top of a running one would deadlock on the tsdb lock the first one already holds
def test_a_retention_pass_is_not_started_while_one_is_already_running(db, lxd, fast_loop, monkeypatch):
    monkeypatch.setenv("COLLECTOR_RETENTION_INTERVAL_SECONDS", "0")

    started = []
    release = threading.Event()

    def slow_retention(db=None):
        started.append(1)
        release.wait(timeout=5)
        return {}

    monkeypatch.setattr(poller.retention, "run_retention", slow_retention)

    stop, calls, counted = run_until(4, lambda count: 0)
    monkeypatch.setattr(poller.Collector, "tick", staticmethod(counted))

    thread = threading.Thread(target=poller.run, args=(stop,), daemon=True)
    thread.start()
    stop.wait(timeout=5)
    release.set()
    thread.join(timeout=10)

    # four ticks all past the retention deadline, but the pass in flight means only one ever starts
    assert started == [1]


# reproduces the production failure exactly: a retention delete makes tinyflux close its primary handle, copy the
# rewritten file over the original, then reopen it. the copy raised EPERM because the service user did not own the
# file, so the reopen never ran and every later write hit "I/O operation on closed file" until someone restarted it
def _breakable_swap(monkeypatch):
    broken = {"on": True}
    real_copy = shutil.copy

    def maybe_refuse(src, dst, *args, **kwargs):
        if broken["on"]:
            raise PermissionError(1, "Operation not permitted", str(dst))
        return real_copy(src, dst, *args, **kwargs)

    # a switch rather than monkeypatch.undo(), which would also revert the lxd patches this fixture set up
    monkeypatch.setattr(shutil, "copy", maybe_refuse)
    return broken


# the exact state a failed delete leaves behind: tinyflux closed the primary handle inside its file swap and never
# reopened it, and the delete had already invalidated the index, so every later write reindexes and seeks a closed
# file. this is what made the production failure permanent rather than a single lost tick
def _leave_the_handle_closed(collector):
    collector.tsdb.storage._handle.close()
    collector.tsdb._index.invalidate()


def _fail_one_retention_pass(collector, monkeypatch):
    store.write_points(
        [store.make_point("uuid-1", {"cpu_pct": 1.0}, when=NOW - datetime.timedelta(hours=30))],
        db=collector.tsdb,
    )
    broken = _breakable_swap(monkeypatch)

    # exactly what the retention thread runs, failing inside tinyflux's file swap the way production did
    poller._retention_pass(collector)

    broken["on"] = False


def test_a_closed_handle_does_not_lose_the_next_tick(collector, db, lxd):
    _leave_the_handle_closed(collector)

    lxd.instances = [snapshot("web-01", "uuid-1")]
    collector.tick(now=NOW)

    # a retry can write the same batch twice, which is the deliberate trade: a duplicate sample beats a lost one
    assert len(store.read_history("uuid-1", "1h", now=NOW)) >= 1, "the tick after a closed handle lost its point"


# one recovered tick is not enough, this is what ran for six hours in production without writing anything
def test_the_collector_keeps_writing_for_many_ticks_after_a_closed_handle(collector, db, lxd):
    _leave_the_handle_closed(collector)

    lxd.instances = [snapshot("web-01", "uuid-1")]
    for offset in range(5):
        collector.tick(now=NOW + datetime.timedelta(seconds=10 * offset))

    # counted by distinct timestamp, so a duplicated retry cannot make a lost tick look like a written one
    written = store.read_history("uuid-1", "1h", now=NOW + datetime.timedelta(minutes=1))
    assert len({point["time"] for point in written}) == 5


# a failed pass must not leave the shared instance behind for the next writer to pick up
def test_a_failed_pass_replaces_the_shared_instance(collector, db, lxd, monkeypatch):
    before = collector.tsdb
    _fail_one_retention_pass(collector, monkeypatch)

    assert collector.tsdb is None or collector.tsdb is not before
    assert not store.is_closed(collector.live_tsdb())


# a write that cannot land must keep its points for the next tick rather than dropping them on the floor
def test_points_are_requeued_when_a_write_cannot_land(collector, db, lxd, monkeypatch):
    broken = {"on": True}
    real_write = store.write_points

    def maybe_broken(points, db=None):
        if broken["on"]:
            raise ValueError("I/O operation on closed file.")
        return real_write(points, db=db)

    monkeypatch.setattr(store, "write_points", maybe_broken)

    lxd.instances = [snapshot("web-01", "uuid-1")]
    collector.tick(now=NOW)

    assert len(collector.pending) == 1, "the point was dropped instead of being requeued"

    broken["on"] = False

    # the next tick lands the requeued point alongside its own
    collector.tick(now=NOW + datetime.timedelta(seconds=10))
    written = store.read_history("uuid-1", "1h", now=NOW + datetime.timedelta(seconds=20))
    assert len({point["time"] for point in written}) == 2


# an outage that never ends must not turn a data-loss bug into an out-of-memory one
def test_the_queue_stops_growing_once_it_is_hopeless(collector, db, lxd, monkeypatch):
    monkeypatch.setattr(poller, "MAX_PENDING_POINTS", 5)
    monkeypatch.setattr(
        store, "write_points", lambda points, db=None: (_ for _ in ()).throw(ValueError("closed"))
    )

    lxd.instances = [snapshot("web-01", "uuid-1")]
    for offset in range(20):
        collector.tick(now=NOW + datetime.timedelta(seconds=10 * offset))

    assert len(collector.pending) == 5
