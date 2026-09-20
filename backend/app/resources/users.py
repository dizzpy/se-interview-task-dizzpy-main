import asyncio
import re

import falcon

from app.db.repos import audit, containers as containers_repo, users as users_repo
from app.db.sqlite import get_connection
from app.middleware.authz import requires_roles
from app.services import lxd_client, quota
from app.tsdb import store

# deliberately loose, the authoritative check on an address is whether google will verify it at sign-in
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

ROLES = ("admin", "user")

# an admin can revoke or re-activate, but nothing can be pushed back to 'invited' once the user has signed in
PATCHABLE_STATUSES = ("active", "revoked")

QUOTA_FIELDS = tuple(quota.QUOTA_COLUMNS[name] for name in quota.DIMENSIONS)

DEFAULT_USAGE_RANGE = "1h"


# a quota is a count of whole units and zero is meaningful, it means the user may allocate nothing at all
def _quota_changes(body, errors):
    changes = {}
    for field in QUOTA_FIELDS:
        if field not in body:
            continue

        value = body[field]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            errors.append(f"{field} must be a whole number of zero or more")
        else:
            changes[field] = value

    return changes


def _bad_request(errors):
    return falcon.HTTPBadRequest(title="invalid request", description="; ".join(errors))


def _serialise_user(row, allocated=None):
    payload = {
        "id": row["id"],
        "email": row["email"],
        "name": row["name"],
        "role": row["role"],
        "status": row["status"],
        "quota": {name: row[quota.QUOTA_COLUMNS[name]] for name in quota.DIMENSIONS},
        "created_at": row["created_at"],
    }

    if allocated is not None:
        payload["allocated"] = allocated

    return payload


class UserCollection:
    auth = requires_roles("admin")

    async def on_get(self, req, resp):
        conn = get_connection()
        try:
            allocated = containers_repo.allocated_by_owner(conn)
            rows = users_repo.list_all(conn)
            zero = {name: 0 for name in quota.DIMENSIONS}
            resp.media = [
                _serialise_user(row, allocated.get(row["id"], zero)) for row in rows
            ]
        finally:
            conn.close()


class UserInvite:
    auth = requires_roles("admin")

    async def on_post(self, req, resp):
        body = await req.get_media()
        errors = []

        email = body.get("email")
        if not isinstance(email, str) or not EMAIL_RE.match(email.strip()):
            errors.append("email must be a valid email address")
        else:
            email = email.strip().lower()

        initial_quota = _quota_changes(body, errors)
        if errors:
            raise _bad_request(errors)

        conn = get_connection()
        try:
            if users_repo.get_by_email(conn, email) is not None:
                raise falcon.HTTPConflict(description=f"{email} is already a user")

            row = users_repo.create_invited_user(conn, email, req.context.user["id"], initial_quota)

            audit.record(
                conn,
                req.context.user["id"],
                "user.invite",
                "user",
                row["id"],
                details={"email": email, "quota": _serialise_user(row)["quota"]},
                ip=req.remote_addr,
            )

            resp.status = falcon.HTTP_201
            resp.media = _serialise_user(row)
        finally:
            conn.close()


class UserItem:
    auth = requires_roles("admin")

    async def on_patch(self, req, resp, user_id):
        actor = req.context.user
        body = await req.get_media()
        errors = []

        changes = _quota_changes(body, errors)

        if "role" in body:
            if body["role"] not in ROLES:
                errors.append(f"role must be one of {', '.join(ROLES)}")
            else:
                changes["role"] = body["role"]

        if "status" in body:
            if body["status"] not in PATCHABLE_STATUSES:
                errors.append(f"status must be one of {', '.join(PATCHABLE_STATUSES)}")
            else:
                changes["status"] = body["status"]

        if not changes and not errors:
            errors.append("send at least one of role, status or a quota field")

        if errors:
            raise _bad_request(errors)

        conn = get_connection()
        try:
            row = users_repo.get_by_id(conn, user_id)
            if row is None:
                raise falcon.HTTPNotFound(description="user not found")

            self._guard_last_admin(conn, row, changes, actor)

            updated = users_repo.update_user(conn, user_id, changes)

            audit.record(
                conn,
                actor["id"],
                "user.update",
                "user",
                user_id,
                details={"changes": changes},
                ip=req.remote_addr,
            )

            resp.media = _serialise_user(updated)
        finally:
            conn.close()

    # demoting or revoking the only remaining admin would leave nobody able to undo it, so it is refused here
    def _guard_last_admin(self, conn, row, changes, actor):
        if row["role"] != "admin" or row["status"] == "revoked":
            return

        losing_admin = changes.get("role") == "user" or changes.get("status") == "revoked"
        if losing_admin and users_repo.count_admins(conn) <= 1:
            raise falcon.HTTPConflict(description="cannot remove the last active admin")


# resolving the row first keeps 404 for a container that does not exist distinct from 400 for a bad body
def _load_container(conn, container_id):
    row = containers_repo.get_by_id(conn, container_id)
    if row is None or row["deleted_at"] is not None:
        raise falcon.HTTPNotFound(description="container not found")
    return row


def _load_grantee(conn, user_id):
    row = users_repo.get_by_id(conn, user_id)
    if row is None:
        raise falcon.HTTPNotFound(description="user not found")

    # granting access to a revoked account would leave a live grant waiting for the account to come back
    if row["status"] == "revoked":
        raise falcon.HTTPConflict(description="cannot grant access to a revoked user")

    return row


class ContainerAccessCollection:
    auth = requires_roles("admin")

    async def on_get(self, req, resp, container_id):
        conn = get_connection()
        try:
            _load_container(conn, container_id)
            resp.media = [
                {
                    "user_id": row["user_id"],
                    "email": row["email"],
                    "granted_at": row["granted_at"],
                    "granted_by": row["granted_by"],
                }
                for row in containers_repo.list_access(conn, container_id)
            ]
        finally:
            conn.close()

    async def on_post(self, req, resp, container_id):
        actor = req.context.user
        body = await req.get_media()

        user_id = body.get("user_id")
        if isinstance(user_id, bool) or not isinstance(user_id, int):
            raise _bad_request(["user_id must be a whole number"])

        conn = get_connection()
        try:
            _load_container(conn, container_id)
            _load_grantee(conn, user_id)

            granted = containers_repo.grant_access(conn, container_id, user_id, actor["id"])

            if granted:
                audit.record(
                    conn,
                    actor["id"],
                    "container.access.grant",
                    "container",
                    container_id,
                    details={"user_id": user_id},
                    ip=req.remote_addr,
                )

            resp.status = falcon.HTTP_201 if granted else falcon.HTTP_200
            resp.media = {"container_id": container_id, "user_id": user_id, "granted": granted}
        finally:
            conn.close()


class ContainerAccessItem:
    auth = requires_roles("admin")

    async def on_delete(self, req, resp, container_id, user_id):
        actor = req.context.user

        conn = get_connection()
        try:
            _load_container(conn, container_id)

            if not containers_repo.revoke_access(conn, container_id, user_id):
                raise falcon.HTTPNotFound(description="no access grant to remove")

            audit.record(
                conn,
                actor["id"],
                "container.access.revoke",
                "container",
                container_id,
                details={"user_id": user_id},
                ip=req.remote_addr,
            )

            resp.status = falcon.HTTP_204
        finally:
            conn.close()


def _subtract(left, right):
    return {name: left[name] - right[name] for name in quota.DIMENSIONS}


# the host denominator comes from lxd rather than a config value, so it tracks the box the app is actually on
def _host_capacity_totals(capacity):
    return {
        "ram_mb": capacity["memory"]["total_mb"],
        "cpu_cores": capacity["cpu"]["total_cores"],
        "disk_gb": sum(pool["total_gb"] for pool in capacity["storage_pools"]),
    }


class Usage:
    auth = requires_roles("admin")

    async def on_get(self, req, resp):
        range_key = req.get_param("range", default=DEFAULT_USAGE_RANGE)
        if range_key not in store.RANGES:
            raise falcon.HTTPBadRequest(
                description=f"range must be one of {', '.join(store.RANGES)}"
            )

        try:
            client = await asyncio.to_thread(lxd_client.get_client)
            capacity = await asyncio.to_thread(lxd_client.host_capacity, client)
        except lxd_client.LXDUnavailable as exc:
            # without lxd there is no honest "available" figure to report, so the whole page fails rather than lie
            raise falcon.HTTPServiceUnavailable(description=str(exc)) from exc

        conn = get_connection()
        try:
            host_total = _host_capacity_totals(capacity)
            host_allocated = containers_repo.allocated_host_totals(conn)
            allocated_by_owner = containers_repo.allocated_by_owner(conn)
            users = users_repo.list_all(conn)
            containers = containers_repo.list_all_active(conn)
        finally:
            conn.close()

        # one tinyflux pass for every container at once, off the event loop like every other filesystem read
        summaries = await asyncio.to_thread(
            store.summarise_all, [row["lxd_uuid"] for row in containers], range_key
        )

        resp.media = {
            "range": range_key,
            "resolution": store.RANGES[range_key]["resolution"],
            "host": {
                "capacity": host_total,
                "allocated": host_allocated,
                "available": _subtract(host_total, host_allocated),
            },
            "users": [self._user_usage(row, allocated_by_owner) for row in users],
            "containers": [self._container_usage(row, summaries) for row in containers],
        }

    def _user_usage(self, row, allocated_by_owner):
        limits = quota.quota_of(row)
        allocated = allocated_by_owner.get(row["id"], {name: 0 for name in quota.DIMENSIONS})

        return {
            "user_id": row["id"],
            "email": row["email"],
            "role": row["role"],
            "status": row["status"],
            "quota": limits,
            "allocated": allocated,
            "remaining": _subtract(limits, allocated),
            "quota_enforced": not quota.is_exempt(row),
        }

    def _container_usage(self, row, summaries):
        return {
            "container_id": row["id"],
            "name": row["lxd_name"],
            "owner_user_id": row["owner_user_id"],
            "allocated": {
                "ram_mb": row["ram_mb"],
                "cpu_cores": row["cpu_cores"],
                "disk_gb": row["disk_gb"],
            },
            "consumption": summaries.get(row["lxd_uuid"], {"samples": 0}),
        }
