import csv
import datetime
import logging
import os
import time

from tinyflux import Point, TagQuery, TimeQuery, TinyFlux

log = logging.getLogger("tsdb")

# tag names are short because every point carries them, cid is the lxd uuid and res is the resolution
TAG_CONTAINER = "cid"
TAG_RESOLUTION = "res"

RESOLUTION_RAW = "raw"
RESOLUTION_5M = "5m"

# the fields a point carries, written by the sprint 3 collector and read back by the history endpoint
FIELDS = (
    "cpu_pct",
    "mem_used_mb",
    "mem_limit_mb",
    "disk_used_mb",
    "disk_limit_mb",
    "rx_bytes",
    "tx_bytes",
    "procs",
    "state_code",
)

# ranges the history endpoint accepts, mapped to a window and the resolution served for that window
RANGES = {
    "1h": {"hours": 1, "resolution": RESOLUTION_RAW},
    "6h": {"hours": 6, "resolution": RESOLUTION_RAW},
    "24h": {"hours": 24, "resolution": RESOLUTION_5M},
}

# a hard ceiling on points returned regardless of what the client asks for, so one request cannot dump the tsdb
MAX_POINTS = 400

# the collector's retention pass rewrites this file in place, so a read landing mid-rewrite sees a torn line
READ_RETRIES = 2
READ_RETRY_DELAY_SECONDS = 0.3


def db_path():
    return os.environ.get("TINYFLUX_DB_PATH", "./data/metrics.tinyflux")


# tinyflux creates the file on first open, so a fresh install reads back an empty series rather than failing
def open_db():
    path = db_path()
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    return TinyFlux(path)


# tinyflux rewrites the file by copying a private temporary file over it, and that copy carries the temp file's
# 0600 across, locking out every other member of the group until the mode the deployment set is put back
FILE_MODE = 0o664


def restore_file_mode(path=None):
    path = path or db_path()
    try:
        if os.path.exists(path):
            os.chmod(path, FILE_MODE)
    except OSError as exc:
        log.warning("could not restore the tinyflux file mode on %s: %s", path, exc)


# a delete makes tinyflux close the primary handle, copy the rewritten file over the original and reopen it, and
# the reopen is skipped when the copy raises, so a failed pass leaves a live instance that can never be written to
def is_closed(db):
    handle = getattr(getattr(db, "storage", None), "_handle", None)
    return handle is None or handle.closed


# closing an instance whose handle is already gone is not an error worth propagating, the caller is discarding it
def close_quietly(db):
    if db is None:
        return
    try:
        db.close()
    except Exception:
        log.debug("ignoring failure while closing a tinyflux instance that is being replaced")


def utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


# tinyflux fields must be numeric, so a missing counter is written as 0 rather than left out of the point
def _numeric_fields(fields):
    payload = {}
    for field in FIELDS:
        value = fields.get(field, 0)
        payload[field] = float(value) if value is not None else 0.0
    return payload


# every write goes through here so no caller has to remember the tag names or the field allowlist
def make_point(lxd_uuid, fields, when=None, resolution=RESOLUTION_RAW):
    return Point(
        time=when or utcnow(),
        tags={TAG_CONTAINER: lxd_uuid, TAG_RESOLUTION: resolution},
        fields=_numeric_fields(fields),
    )


# the collector batches a whole tick into one call, so the file is opened once per tick and not once per container
def write_points(points, db=None):
    if not points:
        return 0

    owned = db is None
    db = db or open_db()
    try:
        db.insert_multiple(points)
    finally:
        if owned:
            db.close()
    return len(points)


def _point_to_dict(point):
    payload = {"time": point.time.isoformat()}
    for field in FIELDS:
        payload[field] = point.fields.get(field)
    return payload


# every nth point rather than an average, the averaging happens in the sprint 3 downsampler not on read
def _thin(points, limit):
    if len(points) <= limit:
        return points

    step = (len(points) // limit) + 1
    return points[::step][:limit]


def _window_query(resolution, start):
    return (TimeQuery() >= start) & (TagQuery()[TAG_RESOLUTION] == resolution)


def _series_query(lxd_uuid, resolution, start):
    return _window_query(resolution, start) & (TagQuery()[TAG_CONTAINER] == lxd_uuid)


# one retry rather than a 500, a chart briefly rendering nothing beats the whole request failing
def _search(query):
    for attempt in range(READ_RETRIES):
        db = open_db()
        try:
            return db.search(query)
        except (ValueError, csv.Error) as exc:
            log.warning("tsdb read failed, the retention pass may be rewriting the file: %s", exc)
        finally:
            db.close()

        if attempt < READ_RETRIES - 1:
            time.sleep(READ_RETRY_DELAY_SECONDS)

    return []


# a client-supplied limit can only ever shrink the response, MAX_POINTS is the ceiling the server enforces
def effective_limit(requested):
    if not requested or requested < 1:
        return MAX_POINTS
    return min(requested, MAX_POINTS)


# reads one container's series, returning an empty list when nothing has been collected yet rather than erroring
def read_history(lxd_uuid, range_key, limit=None, now=None):
    window = RANGES.get(range_key)
    if window is None:
        raise ValueError(f"unsupported range: {range_key}")

    now = now or utcnow()
    start = now - datetime.timedelta(hours=window["hours"])

    points = _search(_series_query(lxd_uuid, window["resolution"], start))
    points.sort(key=lambda point: point.time)
    return [_point_to_dict(point) for point in _thin(points, effective_limit(limit))]


def _values(points, field):
    return [point.fields.get(field) or 0.0 for point in points]


# rx and tx are cumulative counters, so consumption over a window is the difference across it, not a sum
def _counter_delta(points, field):
    values = _values(points, field)
    return max(int(values[-1] - values[0]), 0)


# averages answer "how loaded was it", maxima answer "did it ever get near its limit", the page wants both
def _summarise(points):
    if not points:
        return {"samples": 0}

    points.sort(key=lambda point: point.time)
    cpu = _values(points, "cpu_pct")
    memory = _values(points, "mem_used_mb")
    disk = _values(points, "disk_used_mb")

    return {
        "samples": len(points),
        "from": points[0].time.isoformat(),
        "to": points[-1].time.isoformat(),
        "cpu_pct_avg": round(sum(cpu) / len(cpu), 2),
        "cpu_pct_max": round(max(cpu), 2),
        "mem_used_mb_avg": round(sum(memory) / len(memory), 1),
        "mem_used_mb_max": round(max(memory), 1),
        "disk_used_mb_max": round(max(disk), 1),
        "rx_bytes": _counter_delta(points, "rx_bytes"),
        "tx_bytes": _counter_delta(points, "tx_bytes"),
    }


# one pass over the file for the whole fleet, because a per-container search would rescan the csv once per container
def summarise_all(lxd_uuids, range_key, now=None):
    window = RANGES.get(range_key)
    if window is None:
        raise ValueError(f"unsupported range: {range_key}")

    now = now or utcnow()
    start = now - datetime.timedelta(hours=window["hours"])

    grouped = {lxd_uuid: [] for lxd_uuid in lxd_uuids if lxd_uuid}
    for point in _search(_window_query(window["resolution"], start)):
        bucket = grouped.get(point.tags.get(TAG_CONTAINER))
        if bucket is not None:
            bucket.append(point)

    return {lxd_uuid: _summarise(points) for lxd_uuid, points in grouped.items()}
