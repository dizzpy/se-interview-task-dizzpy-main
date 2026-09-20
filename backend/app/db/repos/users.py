import datetime

# every timestamp in this app is stored as a UTC iso8601 string so text comparison stays sortable
def _now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def get_by_email(conn, email):
    return conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()


def get_by_google_sub(conn, sub):
    return conn.execute("SELECT * FROM users WHERE google_sub = ?", (sub,)).fetchone()


def get_by_id(conn, user_id):
    return conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()


# the very first admin, created only when the bootstrap conditions in the callback hold
def create_bootstrap_admin(conn, email):
    cur = conn.execute(
        "INSERT INTO users (email, role, status, created_at) VALUES (?, 'admin', 'active', ?)",
        (email, _now_iso()),
    )
    conn.commit()
    return get_by_id(conn, cur.lastrowid)


# an invited user exists in the table before they ever sign in, which is what makes access invite-only
def create_invited_user(conn, email, invited_by_user_id, quota=None):
    quota = quota or {}
    cur = conn.execute(
        "INSERT INTO users "
        "(email, role, status, invited_by, quota_ram_mb, quota_cpu_cores, quota_disk_gb, created_at) "
        "VALUES (?, 'user', 'invited', ?, ?, ?, ?, ?)",
        (
            email,
            invited_by_user_id,
            quota.get("quota_ram_mb", 0),
            quota.get("quota_cpu_cores", 0),
            quota.get("quota_disk_gb", 0),
            _now_iso(),
        ),
    )
    conn.commit()
    return get_by_id(conn, cur.lastrowid)


def list_all(conn):
    return conn.execute(
        "SELECT id, email, name, role, status, quota_ram_mb, quota_cpu_cores, quota_disk_gb, "
        "invited_by, created_at FROM users ORDER BY email"
    ).fetchall()


# the only columns a patch may touch, and the fragments are literals in this module so no client string reaches the sql
_PATCHABLE = {
    "role": "role = ?",
    "status": "status = ?",
    "quota_ram_mb": "quota_ram_mb = ?",
    "quota_cpu_cores": "quota_cpu_cores = ?",
    "quota_disk_gb": "quota_disk_gb = ?",
}


# one UPDATE for the whole patch, so a role change and a quota change cannot half-apply
def update_user(conn, user_id, changes):
    fragments = []
    values = []

    # iterating the allowlist rather than the caller's dict is what keeps an unknown key out of the statement
    for column, fragment in _PATCHABLE.items():
        if column in changes:
            fragments.append(fragment)
            values.append(changes[column])

    if not fragments:
        return get_by_id(conn, user_id)

    values.append(user_id)
    conn.execute(f"UPDATE users SET {', '.join(fragments)} WHERE id = ?", tuple(values))
    conn.commit()
    return get_by_id(conn, user_id)


# fills in the google identity on first successful sign-in and flips invited -> active
def activate_user(conn, user_id, google_sub, name, picture):
    conn.execute(
        "UPDATE users SET google_sub = ?, name = ?, picture = ?, status = 'active' WHERE id = ?",
        (google_sub, name, picture, user_id),
    )
    conn.commit()
    return get_by_id(conn, user_id)


# needed when the bootstrap email was already invited as a normal user before first sign-in
def promote_to_admin(conn, user_id):
    conn.execute("UPDATE users SET role = 'admin' WHERE id = ?", (user_id,))
    conn.commit()
    return get_by_id(conn, user_id)


# revoked admins do not count, otherwise revoking the last admin would lock bootstrap out forever
def count_admins(conn):
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM users WHERE role = 'admin' AND status != 'revoked'"
    ).fetchone()
    return row["n"]
