import datetime
import os
import stat

import pytest

from app.tsdb import retention, store

# bucket-aligned on purpose, so every seeded offset below lands in a bucket the test can name
NOW = datetime.datetime(2026, 8, 12, 9, 0, 0, tzinfo=datetime.timezone.utc)


def seed(lxd_uuid, when, resolution=store.RESOLUTION_RAW, **fields):
    payload = {"cpu_pct": 10.0, "mem_used_mb": 100.0, "state_code": 103.0}
    payload.update(fields)
    store.write_points([store.make_point(lxd_uuid, payload, when=when, resolution=resolution)])


def points_at(resolution):
    db = store.open_db()
    try:
        from tinyflux import TagQuery

        found = db.search(TagQuery()[store.TAG_RESOLUTION] == resolution)
    finally:
        db.close()
    return sorted(found, key=lambda point: point.time)


def test_bucket_start_floors_to_five_minutes():
    when = datetime.datetime(2026, 8, 12, 9, 7, 43, tzinfo=datetime.timezone.utc)

    assert retention.bucket_start(when) == datetime.datetime(
        2026, 8, 12, 9, 5, 0, tzinfo=datetime.timezone.utc
    )


def test_raw_points_older_than_a_day_are_replaced_by_five_minute_averages(db):
    old = NOW - datetime.timedelta(hours=30)
    for offset, cpu in enumerate([10.0, 20.0, 30.0]):
        seed("uuid-1", old + datetime.timedelta(seconds=offset * 60), cpu_pct=cpu)

    result = retention.compact(now=NOW)

    assert result == {"raw_removed": 3, "buckets_written": 1}
    assert points_at(store.RESOLUTION_RAW) == []
    summaries = points_at(store.RESOLUTION_5M)
    assert len(summaries) == 1
    assert summaries[0].time == old
    assert summaries[0].fields["cpu_pct"] == 20.0


def test_raw_points_inside_the_last_day_are_left_alone(db):
    seed("uuid-1", NOW - datetime.timedelta(hours=2))

    result = retention.compact(now=NOW)

    assert result == {"raw_removed": 0, "buckets_written": 0}
    assert len(points_at(store.RESOLUTION_RAW)) == 1


def test_each_five_minute_window_becomes_its_own_bucket(db):
    old = NOW - datetime.timedelta(hours=30)
    seed("uuid-1", old)
    seed("uuid-1", old + datetime.timedelta(minutes=4))
    seed("uuid-1", old + datetime.timedelta(minutes=6))

    retention.compact(now=NOW)

    summaries = points_at(store.RESOLUTION_5M)
    assert [point.time for point in summaries] == [old, old + datetime.timedelta(minutes=5)]


def test_two_containers_are_summarised_separately(db):
    old = NOW - datetime.timedelta(hours=30)
    seed("uuid-1", old, cpu_pct=10.0)
    seed("uuid-2", old, cpu_pct=90.0)

    retention.compact(now=NOW)

    by_container = {
        point.tags[store.TAG_CONTAINER]: point.fields["cpu_pct"]
        for point in points_at(store.RESOLUTION_5M)
    }
    assert by_container == {"uuid-1": 10.0, "uuid-2": 90.0}


# averaging a state code would report 102.5, a state that does not exist, so the bucket keeps the last one
def test_state_code_carries_the_last_value_rather_than_an_average(db):
    old = NOW - datetime.timedelta(hours=30)
    seed("uuid-1", old, state_code=103.0)
    seed("uuid-1", old + datetime.timedelta(seconds=60), state_code=102.0)

    retention.compact(now=NOW)

    assert points_at(store.RESOLUTION_5M)[0].fields["state_code"] == 102.0


def test_a_configured_limit_is_not_averaged_across_a_resize(db):
    old = NOW - datetime.timedelta(hours=30)
    seed("uuid-1", old, mem_limit_mb=512.0)
    seed("uuid-1", old + datetime.timedelta(seconds=60), mem_limit_mb=1024.0)

    retention.compact(now=NOW)

    assert points_at(store.RESOLUTION_5M)[0].fields["mem_limit_mb"] == 1024.0


# an interrupted run leaves the summary written and the raw points still there, the next run must not double it
def test_compaction_is_safe_to_run_twice(db):
    old = NOW - datetime.timedelta(hours=30)
    seed("uuid-1", old)

    retention.compact(now=NOW)
    seed("uuid-1", old + datetime.timedelta(seconds=30))
    second = retention.compact(now=NOW)

    assert second["buckets_written"] == 0
    assert len(points_at(store.RESOLUTION_5M)) == 1


def test_summaries_past_the_retention_window_are_deleted(db):
    seed("uuid-1", NOW - datetime.timedelta(days=31), resolution=store.RESOLUTION_5M)
    seed("uuid-1", NOW - datetime.timedelta(days=2), resolution=store.RESOLUTION_5M)

    result = retention.prune(now=NOW)

    assert result == {"summaries_removed": 1}
    assert len(points_at(store.RESOLUTION_5M)) == 1


def test_the_retention_window_comes_from_the_environment(db, monkeypatch):
    monkeypatch.setenv("METRICS_RETENTION_DAYS", "7")
    seed("uuid-1", NOW - datetime.timedelta(days=10), resolution=store.RESOLUTION_5M)

    retention.prune(now=NOW)

    assert points_at(store.RESOLUTION_5M) == []


# a point that has aged past both thresholds in one run must be summarised before the prune can see it
def test_a_full_run_compacts_before_it_prunes(db):
    seed("uuid-1", NOW - datetime.timedelta(days=40))
    seed("uuid-1", NOW - datetime.timedelta(hours=30))

    result = retention.run_retention(now=NOW)

    assert result["raw_removed"] == 2
    assert result["buckets_written"] == 2
    assert result["summaries_removed"] == 1
    assert len(points_at(store.RESOLUTION_5M)) == 1


def test_retention_on_an_empty_database_does_nothing(db):
    assert retention.run_retention(now=NOW) == {
        "raw_removed": 0,
        "buckets_written": 0,
        "summaries_removed": 0,
    }


# what the 24h chart actually reads, the compacted series has to be the one the history endpoint serves
def test_a_compacted_series_is_what_the_24h_range_returns(db):
    old = NOW - datetime.timedelta(hours=30)
    seed("uuid-1", old)

    retention.compact(now=NOW)

    # the summary sits 30h back, so it is only visible from a point in time inside its own 24h window
    assert len(store.read_history("uuid-1", "24h", now=old + datetime.timedelta(hours=1))) == 1


# tinyflux rewrites the file by copying a private temp file over it, which drops the mode to 0600 and locks the
# dev user out of a file the service still owns. the mode has to survive a pass that actually rewrote the file
def test_a_pass_that_rewrites_the_file_keeps_it_group_readable(db):
    old = store.utcnow() - datetime.timedelta(hours=30)
    store.write_points([store.make_point("uuid-1", {"cpu_pct": 1.0}, when=old)])
    os.chmod(store.db_path(), 0o664)

    result = retention.run_retention()

    assert result["raw_removed"] == 1, "the file was not rewritten, so this proves nothing"
    assert stat.S_IMODE(os.stat(store.db_path()).st_mode) == 0o664


# a pass that raised part way through still rewrote the file, so it must not leave the tightened mode behind
def test_the_mode_is_restored_even_when_a_pass_fails(db, monkeypatch):
    old = store.utcnow() - datetime.timedelta(hours=30)
    store.write_points([store.make_point("uuid-1", {"cpu_pct": 1.0}, when=old)])
    os.chmod(store.db_path(), 0o664)

    monkeypatch.setattr(
        retention, "prune", lambda db=None, now=None: (_ for _ in ()).throw(RuntimeError("boom"))
    )

    with pytest.raises(RuntimeError):
        retention.run_retention()

    assert stat.S_IMODE(os.stat(store.db_path()).st_mode) == 0o664
