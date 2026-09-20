import datetime

# the column list is written out rather than SELECT *, so a later migration cannot silently widen a response
COLUMNS = (
    "c.id, c.lxd_uuid, c.lxd_name, c.owner_user_id, c.description, "
    "c.ram_mb, c.cpu_cores, c.disk_gb, c.image, c.storage_pool, c.network, "
    "c.created_at, c.deleted_at"
)


def _now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


# admin sees every live container, anyone else sees only what they own or have been granted
def list_visible(conn, user):
    if user["role"] == "admin":
        return conn.execute(
            f"SELECT {COLUMNS}, m.snapshot_json, m.collected_at, m.stale "
            "FROM containers c "
            "LEFT JOIN metrics_latest m ON m.container_id = c.id "
            "WHERE c.deleted_at IS NULL "
            "ORDER BY c.lxd_name"
        ).fetchall()

    return conn.execute(
        f"SELECT {COLUMNS}, m.snapshot_json, m.collected_at, m.stale "
        "FROM containers c "
        "LEFT JOIN metrics_latest m ON m.container_id = c.id "
        "LEFT JOIN container_access a ON a.container_id = c.id AND a.user_id = ? "
        "WHERE c.deleted_at IS NULL AND (c.owner_user_id = ? OR a.user_id IS NOT NULL) "
        "ORDER BY c.lxd_name",
        (user["id"], user["id"]),
    ).fetchall()


# deliberately ignores access, the caller checks visibility separately so it can tell 404 apart from 403
def get_by_id(conn, container_id):
    return conn.execute(
        f"SELECT {COLUMNS} FROM containers c WHERE c.id = ?", (container_id,)
    ).fetchone()


def get_by_uuid(conn, lxd_uuid):
    return conn.execute(
        f"SELECT {COLUMNS} FROM containers c WHERE c.lxd_uuid = ?", (lxd_uuid,)
    ).fetchone()


# a live name collision matters, a soft-deleted row holding the same name does not block a fresh create
def active_name_exists(conn, lxd_name):
    row = conn.execute(
        "SELECT 1 FROM containers WHERE lxd_name = ? AND deleted_at IS NULL", (lxd_name,)
    ).fetchone()
    return row is not None


def user_has_access(conn, container_id, user):
    if user["role"] == "admin":
        return True

    row = conn.execute(
        "SELECT 1 FROM containers c "
        "LEFT JOIN container_access a ON a.container_id = c.id AND a.user_id = ? "
        "WHERE c.id = ? AND (c.owner_user_id = ? OR a.user_id IS NOT NULL)",
        (user["id"], container_id, user["id"]),
    ).fetchone()
    return row is not None


# no commit here, the quota service calls this inside its own transaction so the check and the insert are one unit
# an lxd create takes long enough for the collector to poll mid-flight and adopt the instance first, so this
# claims that ownerless row instead of inserting a second one and losing the whole create to a unique violation
def create_in_transaction(conn, spec, lxd_uuid, owner_user_id):
    conn.execute(
        "INSERT INTO containers "
        "(lxd_uuid, lxd_name, owner_user_id, description, ram_mb, cpu_cores, disk_gb, "
        "image, storage_pool, network, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(lxd_uuid) DO UPDATE SET "
        "lxd_name = excluded.lxd_name, "
        "owner_user_id = excluded.owner_user_id, "
        "description = excluded.description, "
        "ram_mb = excluded.ram_mb, "
        "cpu_cores = excluded.cpu_cores, "
        "disk_gb = excluded.disk_gb, "
        "image = excluded.image, "
        "storage_pool = excluded.storage_pool, "
        "network = excluded.network, "
        "deleted_at = NULL",
        (
            lxd_uuid,
            spec["name"],
            owner_user_id,
            spec.get("description"),
            spec["ram_mb"],
            spec["cpu_cores"],
            spec["disk_gb"],
            spec["image"],
            spec["storage_pool"],
            spec["network"],
            _now_iso(),
        ),
    )

    # lastrowid is meaningless when the upsert took the update branch, so the row is fetched by the key instead
    return get_by_uuid(conn, lxd_uuid)


def create(conn, spec, lxd_uuid, owner_user_id):
    row = create_in_transaction(conn, spec, lxd_uuid, owner_user_id)
    conn.commit()
    return row


# the collector reconciles against this list, so it is the live rows only and carries no metrics join
def list_active(conn):
    return conn.execute(
        "SELECT id, lxd_uuid, lxd_name FROM containers WHERE deleted_at IS NULL"
    ).fetchall()


# an instance created outside this app still has to be visible, so the collector records it with no owner
def adopt(conn, snapshot):
    cur = conn.execute(
        "INSERT INTO containers "
        "(lxd_uuid, lxd_name, owner_user_id, ram_mb, cpu_cores, disk_gb, "
        "image, storage_pool, network, created_at) "
        "VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?)",
        (
            snapshot["lxd_uuid"],
            snapshot["lxd_name"],
            snapshot["mem_limit_mb"],
            snapshot["cpu_cores"],
            snapshot["disk_limit_mb"] // 1024,
            snapshot["image"],
            snapshot["storage_pool"],
            snapshot["network"],
            _now_iso(),
        ),
    )
    conn.commit()
    return get_by_id(conn, cur.lastrowid)


# same split as create, the quota re-check and this update have to land in one transaction
def update_limits_in_transaction(conn, container_id, ram_mb, cpu_cores, disk_gb):
    conn.execute(
        "UPDATE containers SET ram_mb = ?, cpu_cores = ?, disk_gb = ? WHERE id = ?",
        (ram_mb, cpu_cores, disk_gb, container_id),
    )
    return get_by_id(conn, container_id)


def update_limits(conn, container_id, ram_mb, cpu_cores, disk_gb):
    row = update_limits_in_transaction(conn, container_id, ram_mb, cpu_cores, disk_gb)
    conn.commit()
    return row


# a rename in lxd must not orphan the row, which is the whole reason the table is keyed on lxd_uuid
def update_name(conn, container_id, lxd_name):
    conn.execute("UPDATE containers SET lxd_name = ? WHERE id = ?", (lxd_name, container_id))
    conn.commit()
    return get_by_id(conn, container_id)


# soft delete, the row stays so audit rows and history keyed on this id still resolve
def soft_delete(conn, container_id):
    conn.execute(
        "UPDATE containers SET deleted_at = ? WHERE id = ? AND deleted_at IS NULL",
        (_now_iso(), container_id),
    )
    conn.commit()
    return get_by_id(conn, container_id)


SUMS = (
    "COALESCE(SUM(ram_mb), 0) AS ram_mb, "
    "COALESCE(SUM(cpu_cores), 0) AS cpu_cores, "
    "COALESCE(SUM(disk_gb), 0) AS disk_gb"
)


def _totals(row):
    return {"ram_mb": row["ram_mb"], "cpu_cores": row["cpu_cores"], "disk_gb": row["disk_gb"]}


# sums what a user has allocated, which is what the quota check compares against their limits
def allocated_totals(conn, user_id, exclude_container_id=None):
    # a limit change must not be charged twice, so the container being resized drops out of its owner's current total
    row = conn.execute(
        f"SELECT {SUMS} FROM containers "
        "WHERE owner_user_id = ? AND deleted_at IS NULL AND (? IS NULL OR id != ?)",
        (user_id, exclude_container_id, exclude_container_id),
    ).fetchone()
    return _totals(row)


# everything allocated on the host, including containers adopted with no owner
def allocated_host_totals(conn):
    row = conn.execute(f"SELECT {SUMS} FROM containers WHERE deleted_at IS NULL").fetchone()
    return _totals(row)


# one grouped query rather than one per user, so the usage page does not scale its query count with the user list
def allocated_by_owner(conn):
    rows = conn.execute(
        f"SELECT owner_user_id, {SUMS} FROM containers "
        "WHERE deleted_at IS NULL AND owner_user_id IS NOT NULL "
        "GROUP BY owner_user_id"
    ).fetchall()
    return {row["owner_user_id"]: _totals(row) for row in rows}


def list_all_active(conn):
    return conn.execute(
        f"SELECT {COLUMNS} FROM containers c WHERE c.deleted_at IS NULL ORDER BY c.lxd_name"
    ).fetchall()


# re-granting is a no-op rather than an error, so an admin clicking twice does not get a spurious conflict
def grant_access(conn, container_id, user_id, granted_by):
    cur = conn.execute(
        "INSERT OR IGNORE INTO container_access (container_id, user_id, granted_at, granted_by) "
        "VALUES (?, ?, ?, ?)",
        (container_id, user_id, _now_iso(), granted_by),
    )
    conn.commit()
    return cur.rowcount == 1


def revoke_access(conn, container_id, user_id):
    cur = conn.execute(
        "DELETE FROM container_access WHERE container_id = ? AND user_id = ?",
        (container_id, user_id),
    )
    conn.commit()
    return cur.rowcount == 1


def list_access(conn, container_id):
    return conn.execute(
        "SELECT a.user_id, u.email, a.granted_at, a.granted_by "
        "FROM container_access a JOIN users u ON u.id = a.user_id "
        "WHERE a.container_id = ? ORDER BY u.email",
        (container_id,),
    ).fetchall()
