import datetime
import os

from tinyflux import TagQuery, TimeQuery

from app.tsdb import store

# raw points survive a day, which is long enough for the 1h and 6h charts to be served at full resolution
RAW_MAX_AGE_HOURS = 24

# 5 minutes is what the 24h chart is served at, 288 points a day per container
BUCKET_SECONDS = 300

DEFAULT_RETENTION_DAYS = 30

# the collector calls this on its own timer, an hour is far finer than the 24h and 30d thresholds it enforces
RETENTION_INTERVAL_SECONDS = 3600

# these are configured levels rather than measurements, averaging them would invent values that never applied
LAST_VALUE_FIELDS = ("state_code", "mem_limit_mb", "disk_limit_mb")


def retention_days():
    return int(os.environ.get("METRICS_RETENTION_DAYS", DEFAULT_RETENTION_DAYS))


# configurable for the same reason the poll interval is: a pass that only fires hourly cannot be observed running
# against a real deployment without waiting an hour for it
def retention_interval_seconds():
    return int(
        os.environ.get("COLLECTOR_RETENTION_INTERVAL_SECONDS", RETENTION_INTERVAL_SECONDS)
    )


# floor to the bucket the point belongs in, so every point in the same 5 minutes lands on the same timestamp
def bucket_start(when):
    epoch_seconds = int(when.timestamp())
    floored = epoch_seconds - (epoch_seconds % BUCKET_SECONDS)
    return datetime.datetime.fromtimestamp(floored, datetime.timezone.utc)


def _group_into_buckets(points):
    buckets = {}
    for point in points:
        key = (point.tags.get(store.TAG_CONTAINER), bucket_start(point.time))
        buckets.setdefault(key, []).append(point)
    return buckets


# average every measured field over the bucket, but carry levels forward as the last value seen in it
def _summarise(group):
    ordered = sorted(group, key=lambda point: point.time)
    fields = {}

    for field in store.FIELDS:
        values = [point.fields.get(field) for point in ordered if point.fields.get(field) is not None]
        if not values:
            fields[field] = 0.0
        elif field in LAST_VALUE_FIELDS:
            fields[field] = values[-1]
        else:
            fields[field] = sum(values) / len(values)

    return fields


# downsamples raw points past RAW_MAX_AGE_HOURS into 5-minute buckets, then drops the raw points it summarised
def compact(db=None, now=None):
    now = now or store.utcnow()
    cutoff = now - datetime.timedelta(hours=RAW_MAX_AGE_HOURS)

    owned = db is None
    db = db or store.open_db()
    try:
        old_raw = TimeQuery() < cutoff
        raw_points = db.search(old_raw & (TagQuery()[store.TAG_RESOLUTION] == store.RESOLUTION_RAW))
        if not raw_points:
            return {"raw_removed": 0, "buckets_written": 0}

        # a crash between the insert and the remove would otherwise double-count a bucket on the next run
        already_written = {
            (point.tags.get(store.TAG_CONTAINER), point.time)
            for point in db.search(
                old_raw & (TagQuery()[store.TAG_RESOLUTION] == store.RESOLUTION_5M)
            )
        }

        summaries = [
            store.make_point(uuid, _summarise(group), when=start, resolution=store.RESOLUTION_5M)
            for (uuid, start), group in sorted(_group_into_buckets(raw_points).items())
            if (uuid, start) not in already_written
        ]

        # written before the delete, so an interrupted run leaves duplicated data rather than missing data
        if summaries:
            db.insert_multiple(summaries)

        removed = db.remove(old_raw & (TagQuery()[store.TAG_RESOLUTION] == store.RESOLUTION_RAW))
    finally:
        if owned:
            db.close()

    return {"raw_removed": removed, "buckets_written": len(summaries)}


# drops the compacted series once it is past the configured retention, which is what bounds the file size
def prune(db=None, now=None):
    now = now or store.utcnow()
    cutoff = now - datetime.timedelta(days=retention_days())

    owned = db is None
    db = db or store.open_db()
    try:
        removed = db.remove(
            (TimeQuery() < cutoff) & (TagQuery()[store.TAG_RESOLUTION] == store.RESOLUTION_5M)
        )
    finally:
        if owned:
            db.close()

    return {"summaries_removed": removed}


# compact first, so a point that ages past both thresholds in one run is summarised before it is pruned
def run_retention(db=None, now=None):
    now = now or store.utcnow()
    try:
        result = compact(db=db, now=now)
        result.update(prune(db=db, now=now))
        return result
    finally:
        # either pass may have rewritten the file, and a partial run leaves the tightened mode behind just as a
        # complete one does, so the mode is put back whether or not this returned cleanly
        store.restore_file_mode()
