import datetime
import json


def _now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


# details is stored as json text because what is worth recording differs per action and the schema should not chase it
def record(conn, actor_user_id, action, target_type, target_id, details=None, ip=None):
    conn.execute(
        "INSERT INTO audit_log (actor_user_id, action, target_type, target_id, details_json, ts, ip) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            actor_user_id,
            action,
            target_type,
            str(target_id) if target_id is not None else None,
            json.dumps(details) if details is not None else None,
            _now_iso(),
            ip,
        ),
    )
    conn.commit()


def list_for_target(conn, target_type, target_id, limit=50):
    return conn.execute(
        "SELECT * FROM audit_log WHERE target_type = ? AND target_id = ? "
        "ORDER BY id DESC LIMIT ?",
        (target_type, str(target_id), limit),
    ).fetchall()
