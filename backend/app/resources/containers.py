import asyncio
import json

import falcon

from app.db.repos import audit, containers as containers_repo, users as users_repo
from app.db.sqlite import get_connection
from app.middleware.authz import per_method, requires_roles
from app.services import lxd_client, quota
from app.services.container_spec import SpecInvalid, validate_create, validate_limit_update

TRUTHY = ("true", "1", "yes")


# pylxd is blocking and this is an asgi app, so every lxd call is pushed off the event loop thread
async def _lxd(func, *args):
    return await asyncio.to_thread(func, *args)


# one place that turns our typed lxd failures into status codes, so no resource invents its own mapping
def translate_lxd_error(exc):
    if isinstance(exc, lxd_client.LXDNotFound):
        return falcon.HTTPNotFound(description=str(exc))
    if isinstance(exc, lxd_client.LXDOperationFailed):
        return falcon.HTTPBadRequest(description=str(exc))
    return falcon.HTTPServiceUnavailable(description=str(exc))


LXD_ERRORS = (lxd_client.LXDNotFound, lxd_client.LXDOperationFailed, lxd_client.LXDUnavailable)


def _serialise(row):
    payload = {
        "id": row["id"],
        "lxd_uuid": row["lxd_uuid"],
        "name": row["lxd_name"],
        "owner_user_id": row["owner_user_id"],
        "description": row["description"],
        "limits": {
            "ram_mb": row["ram_mb"],
            "cpu_cores": row["cpu_cores"],
            "disk_gb": row["disk_gb"],
        },
        "image": row["image"],
        "storage_pool": row["storage_pool"],
        "network": row["network"],
        "created_at": row["created_at"],
    }

    # the list query joins metrics_latest, the single-row query does not, so the keys are optional here
    if "snapshot_json" in row.keys():
        snapshot = json.loads(row["snapshot_json"]) if row["snapshot_json"] else None
        payload["metrics"] = snapshot
        payload["collected_at"] = row["collected_at"]
        payload["stale"] = bool(row["stale"]) if row["stale"] is not None else None

    return payload


# over budget is a 409 with the real remaining numbers rather than falcon's generic error body
def _quota_refusal(resp, exc):
    resp.status = falcon.HTTP_409
    resp.media = exc.payload()


# only an admin can create, so the container is charged to the user it is being created for and not to the creator
def resolve_owner(conn, body, actor):
    owner_id = body.get("owner_user_id")
    if owner_id is None:
        return actor

    if isinstance(owner_id, bool) or not isinstance(owner_id, int):
        raise falcon.HTTPBadRequest(description="owner_user_id must be a whole number")

    owner = users_repo.get_by_id(conn, owner_id)
    if owner is None:
        raise falcon.HTTPNotFound(description="owner_user_id does not match a user")

    # a revoked account cannot sign in, so a container assigned to one would be reachable by nobody but an admin
    if owner["status"] == "revoked":
        raise falcon.HTTPConflict(description="cannot assign a container to a revoked user")

    return owner


# resolves the row and the caller's right to touch it, 404 when it does not exist and 403 when it is not theirs
def load_accessible(conn, container_id, user):
    row = containers_repo.get_by_id(conn, container_id)
    if row is None or row["deleted_at"] is not None:
        raise falcon.HTTPNotFound(description="container not found")

    if not containers_repo.user_has_access(conn, container_id, user):
        raise falcon.HTTPForbidden(description="container not assigned to you")

    return row


class ContainerCollection:
    # the brief reserves create for admins, a container user may only read the containers assigned to them
    auth = per_method(
        GET=requires_roles("admin", "user"),
        POST=requires_roles("admin"),
    )

    async def on_get(self, req, resp):
        conn = get_connection()
        try:
            rows = containers_repo.list_visible(conn, req.context.user)
            resp.media = [_serialise(row) for row in rows]
        finally:
            conn.close()

    async def on_post(self, req, resp):
        user = req.context.user
        body = await req.get_media()

        try:
            client = await _lxd(lxd_client.get_client)
            capacity = await _lxd(lxd_client.host_capacity, client)
        except LXD_ERRORS as exc:
            raise translate_lxd_error(exc) from exc

        # every numeric field is re-checked here against the live host, whatever the browser already validated
        try:
            spec = validate_create(body, capacity)
        except SpecInvalid as exc:
            raise falcon.HTTPBadRequest(
                title="invalid container spec", description="; ".join(exc.errors)
            ) from exc

        conn = get_connection()
        try:
            if containers_repo.active_name_exists(conn, spec["name"]):
                raise falcon.HTTPConflict(description=f"container named {spec['name']} already exists")

            owner = resolve_owner(conn, body, user)

            # a cheap pre-check so an obviously over-budget request never reaches lxd, the binding one runs below
            try:
                quota.check(conn, owner, spec)
            except quota.QuotaExceeded as exc:
                _quota_refusal(resp, exc)
                return

            try:
                instance = await _lxd(lxd_client.create_instance, client, spec)
            except LXD_ERRORS as exc:
                raise translate_lxd_error(exc) from exc

            lxd_uuid = lxd_client.instance_uuid(instance)

            # the row cannot be written before this point because it needs the uuid lxd only issues on create
            try:
                row = await asyncio.to_thread(quota.create_within_quota, owner, spec, lxd_uuid)
            except quota.QuotaExceeded as exc:
                await _lxd(lxd_client.delete_instance, client, spec["name"])
                _quota_refusal(resp, exc)
                return
            except Exception:
                # an instance lxd created but sqlite never recorded would be invisible to this app forever
                await _lxd(lxd_client.delete_instance, client, spec["name"])
                raise

            audit.record(
                conn,
                user["id"],
                "container.create",
                "container",
                row["id"],
                details={
                    "name": spec["name"],
                    "limits": _serialise(row)["limits"],
                    "owner_user_id": owner["id"],
                },
                ip=req.remote_addr,
            )

            resp.status = falcon.HTTP_201
            resp.media = _serialise(row)
        finally:
            conn.close()


class ContainerItem:
    # lifecycle, limits and delete are all admin only, a container user gets read access and nothing more
    auth = per_method(
        GET=requires_roles("admin", "user"),
        PATCH=requires_roles("admin"),
        DELETE=requires_roles("admin"),
    )

    async def on_get(self, req, resp, container_id):
        conn = get_connection()
        try:
            row = load_accessible(conn, container_id, req.context.user)
            resp.media = _serialise(row)
        finally:
            conn.close()

    async def on_patch(self, req, resp, container_id):
        user = req.context.user
        body = await req.get_media()
        action = body.get("action")
        limits = body.get("limits")

        # accepting both in one request would make the audit trail ambiguous about what actually changed
        if bool(action) == bool(limits):
            raise falcon.HTTPBadRequest(
                description="send exactly one of action or limits"
            )

        conn = get_connection()
        try:
            row = load_accessible(conn, container_id, user)

            try:
                client = await _lxd(lxd_client.get_client)

                if action:
                    await _lxd(lxd_client.run_action, client, row["lxd_name"], action)
                    updated = row
                else:
                    capacity = await _lxd(lxd_client.host_capacity, client)
                    try:
                        spec = validate_limit_update(limits, capacity, row["storage_pool"])
                    except SpecInvalid as exc:
                        raise falcon.HTTPBadRequest(
                            title="invalid limits", description="; ".join(exc.errors)
                        ) from exc

                    try:
                        updated = await self._apply_limits(client, row, container_id, spec)
                    except quota.QuotaExceeded as exc:
                        _quota_refusal(resp, exc)
                        return
            except LXD_ERRORS as exc:
                raise translate_lxd_error(exc) from exc

            audit.record(
                conn,
                user["id"],
                "container.action" if action else "container.limits",
                "container",
                container_id,
                details={"action": action} if action else {"limits": limits},
                ip=req.remote_addr,
            )

            resp.media = _serialise(updated)
        finally:
            conn.close()

    # the row moves first because undoing a sqlite update is reliable, whereas undoing lxd needs lxd to still be up
    async def _apply_limits(self, client, row, container_id, spec):
        updated = await asyncio.to_thread(quota.update_limits_within_quota, container_id, spec)

        try:
            await _lxd(
                lxd_client.update_limits,
                client,
                row["lxd_name"],
                spec["ram_mb"],
                spec["cpu_cores"],
                spec["disk_gb"],
            )
        except Exception:
            conn = get_connection()
            try:
                containers_repo.update_limits(
                    conn, container_id, row["ram_mb"], row["cpu_cores"], row["disk_gb"]
                )
            finally:
                conn.close()
            raise

        return updated

    async def on_delete(self, req, resp, container_id):
        user = req.context.user

        # deleting a container is irreversible in lxd, so it takes an explicit confirmation rather than a bare verb
        if not await self._confirmed(req):
            raise falcon.HTTPBadRequest(
                description="delete requires confirm=true as a query parameter or body field"
            )

        conn = get_connection()
        try:
            row = load_accessible(conn, container_id, user)

            try:
                client = await _lxd(lxd_client.get_client)
                await _lxd(lxd_client.delete_instance, client, row["lxd_name"])
            except lxd_client.LXDNotFound:
                # already gone from lxd, the soft delete below still has to run so the row stops showing up
                pass
            except LXD_ERRORS as exc:
                raise translate_lxd_error(exc) from exc

            containers_repo.soft_delete(conn, container_id)

            audit.record(
                conn,
                user["id"],
                "container.delete",
                "container",
                container_id,
                details={"name": row["lxd_name"]},
                ip=req.remote_addr,
            )

            resp.status = falcon.HTTP_204
        finally:
            conn.close()

    async def _confirmed(self, req):
        if req.get_param("confirm", default="").lower() in TRUTHY:
            return True

        # a delete may legitimately arrive with no body at all, which is not an error on its own
        try:
            body = await req.get_media()
        except falcon.HTTPBadRequest:
            return False

        return str(body.get("confirm", "")).lower() in TRUTHY if isinstance(body, dict) else False
