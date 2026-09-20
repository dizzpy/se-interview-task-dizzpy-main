import datetime
import json

# a snapshot older than this is treated as stale even if the collector never got round to flagging it
STALE_AFTER_SECONDS = 30


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


# reading the snapshot table instead of lxd is what keeps the dashboard poll cheap, no lxd call happens here
def latest_visible(conn, user):
    if user["role"] == "admin":
        rows = conn.execute(
            "SELECT c.id AS container_id, c.lxd_name, c.lxd_uuid, c.owner_user_id, "
            "m.snapshot_json, m.collected_at, m.stale "
            "FROM containers c "
            "LEFT JOIN metrics_latest m ON m.container_id = c.id "
            "WHERE c.deleted_at IS NULL "
            "ORDER BY c.lxd_name"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT c.id AS container_id, c.lxd_name, c.lxd_uuid, c.owner_user_id, "
            "m.snapshot_json, m.collected_at, m.stale "
            "FROM containers c "
            "LEFT JOIN metrics_latest m ON m.container_id = c.id "
            "LEFT JOIN container_access a ON a.container_id = c.id AND a.user_id = ? "
            "WHERE c.deleted_at IS NULL AND (c.owner_user_id = ? OR a.user_id IS NOT NULL) "
            "ORDER BY c.lxd_name",
            (user["id"], user["id"]),
        ).fetchall()

    return [_serialise(row) for row in rows]


# the collector flags stale when lxd is down, this adds the case where the collector itself stopped running
def _is_stale(collected_at, flagged):
    if flagged:
        return True
    if collected_at is None:
        return True

    try:
        collected = datetime.datetime.fromisoformat(collected_at)
    except ValueError:
        return True

    return (_now() - collected).total_seconds() > STALE_AFTER_SECONDS


# a container with no row yet reads as null metrics rather than a missing entry, so the ui can show every container
def _serialise(row):
    snapshot = json.loads(row["snapshot_json"]) if row["snapshot_json"] else None
    return {
        "container_id": row["container_id"],
        "name": row["lxd_name"],
        "lxd_uuid": row["lxd_uuid"],
        "owner_user_id": row["owner_user_id"],
        "metrics": snapshot,
        "collected_at": row["collected_at"],
        "stale": _is_stale(row["collected_at"], row["stale"]),
    }


# used by the sprint 3 collector, kept here so every metrics_latest query lives in one file
def upsert(conn, container_id, snapshot, collected_at=None, stale=0):
    conn.execute(
        "INSERT INTO metrics_latest (container_id, snapshot_json, collected_at, stale) "
        "VALUES (?, ?, ?, ?) "
        "ON CONFLICT(container_id) DO UPDATE SET "
        "snapshot_json = excluded.snapshot_json, "
        "collected_at = excluded.collected_at, "
        "stale = excluded.stale",
        (container_id, json.dumps(snapshot), collected_at or _now().isoformat(), stale),
    )
    conn.commit()


# lxd being down marks every row stale while keeping the last known values visible
def mark_all_stale(conn):
    conn.execute("UPDATE metrics_latest SET stale = 1")
    conn.commit()
