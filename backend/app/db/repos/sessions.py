import datetime
import secrets

SESSION_TTL_DAYS = 7


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


# the token is the primary key itself, so there is nothing to forge and nothing to sign
def create_session(conn, user_id, user_agent, ip):
    session_id = secrets.token_urlsafe(32)
    now = _now()
    expires_at = now + datetime.timedelta(days=SESSION_TTL_DAYS)
    conn.execute(
        "INSERT INTO sessions (id, user_id, created_at, expires_at, user_agent, ip) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (session_id, user_id, now.isoformat(), expires_at.isoformat(), user_agent, ip),
    )
    conn.commit()
    return session_id


# expiry is compared as text because every timestamp is written in the same utc iso8601 format
def get_session_user(conn, session_id):
    return conn.execute(
        "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id "
        "WHERE s.id = ? AND s.expires_at > ? AND u.status = 'active'",
        (session_id, _now().isoformat()),
    ).fetchone()


# logout deletes the row, which is the whole reason sessions live in the database
def delete_session(conn, session_id):
    conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
    conn.commit()
