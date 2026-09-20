import contextlib

from app.db.repos import containers as containers_repo, users as users_repo
from app.db.sqlite import get_connection

DIMENSIONS = ("ram_mb", "cpu_cores", "disk_gb")

# the users table stores each limit under quota_<dimension>, mapped once here rather than spelled out at each use
QUOTA_COLUMNS = {name: f"quota_{name}" for name in DIMENSIONS}


# carries the real numbers so the 409 body can tell the caller how much smaller their request has to be
class QuotaExceeded(Exception):
    def __init__(self, exceeded, remaining, requested):
        super().__init__("quota exceeded for " + ", ".join(exceeded))
        self.exceeded = exceeded
        self.remaining = remaining
        self.requested = requested

    def payload(self):
        body = {"error": "quota_exceeded", "exceeded": list(self.exceeded)}
        for name in DIMENSIONS:
            body[f"remaining_{name}"] = self.remaining[name]
            body[f"requested_{name}"] = self.requested[name]
        return body


# admins are not metered, an admin can raise their own quota with a single patch so metering them buys no protection
def is_exempt(user):
    return user["role"] == "admin"


def quota_of(user):
    return {name: user[QUOTA_COLUMNS[name]] for name in DIMENSIONS}


# quota measures allocated, not used, so a stopped container still holds the slice of the host it reserved
def remaining(conn, user, exclude_container_id=None):
    limits = quota_of(user)
    allocated = containers_repo.allocated_totals(conn, user["id"], exclude_container_id)
    return {name: limits[name] - allocated[name] for name in DIMENSIONS}


def check(conn, user, spec, exclude_container_id=None):
    if is_exempt(user):
        return

    left = remaining(conn, user, exclude_container_id)
    requested = {name: spec[name] for name in DIMENSIONS}

    exceeded = [name for name in DIMENSIONS if requested[name] > left[name]]
    if exceeded:
        raise QuotaExceeded(exceeded, left, requested)


# BEGIN IMMEDIATE takes the write lock before the quota SELECT, so two requests cannot both read pre-insert totals
@contextlib.contextmanager
def write_transaction(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except Exception:
        conn.rollback()
        raise
    conn.commit()


# owns its own connection because it owns a transaction, which also lets the caller run it off the event loop
def create_within_quota(user, spec, lxd_uuid):
    conn = get_connection()
    try:
        with write_transaction(conn):
            # the quota is re-read inside the lock too, so a quota an admin lowered mid-request is the one applied
            check(conn, users_repo.get_by_id(conn, user["id"]), spec)
            return containers_repo.create_in_transaction(conn, spec, lxd_uuid, user["id"])
    finally:
        conn.close()


# a limit change is charged to the container's owner, who is not necessarily the admin making the change
def update_limits_within_quota(container_id, spec):
    conn = get_connection()
    try:
        with write_transaction(conn):
            row = containers_repo.get_by_id(conn, container_id)
            owner = (
                users_repo.get_by_id(conn, row["owner_user_id"])
                if row["owner_user_id"] is not None
                else None
            )

            # a container adopted from outside the app has no owner, so there is no quota to charge the change to
            if owner is not None:
                check(conn, owner, spec, exclude_container_id=container_id)

            return containers_repo.update_limits_in_transaction(
                conn, container_id, spec["ram_mb"], spec["cpu_cores"], spec["disk_gb"]
            )
    finally:
        conn.close()
