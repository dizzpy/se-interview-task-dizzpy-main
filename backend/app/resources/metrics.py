import asyncio

import falcon

from app.db.repos import containers as containers_repo, metrics as metrics_repo
from app.db.sqlite import get_connection
from app.middleware.authz import requires_roles
from app.tsdb import store

DEFAULT_RANGE = "1h"


# reads the snapshot table only, this endpoint must never touch lxd or the dashboard poll stops being cheap
class MetricsLatest:
    auth = requires_roles("admin", "user")

    async def on_get(self, req, resp):
        conn = get_connection()
        try:
            resp.media = metrics_repo.latest_visible(conn, req.context.user)
        finally:
            conn.close()


class ContainerHistory:
    auth = requires_roles("admin", "user")

    async def on_get(self, req, resp, container_id):
        range_key = req.get_param("range", default=DEFAULT_RANGE)
        if range_key not in store.RANGES:
            raise falcon.HTTPBadRequest(
                description=f"range must be one of {', '.join(store.RANGES)}"
            )

        # the client can ask for fewer points but never for more, the ceiling is decided here and not by the caller
        limit = store.effective_limit(req.get_param_as_int("limit", default=0))

        conn = get_connection()
        try:
            row = containers_repo.get_by_id(conn, container_id)
            if row is None or row["deleted_at"] is not None:
                raise falcon.HTTPNotFound(description="container not found")

            if not containers_repo.user_has_access(conn, container_id, req.context.user):
                raise falcon.HTTPForbidden(description="container not assigned to you")

            lxd_uuid = row["lxd_uuid"]
        finally:
            conn.close()

        # tinyflux reads hit the filesystem, so they go off the event loop like every other blocking call
        points = await asyncio.to_thread(store.read_history, lxd_uuid, range_key, limit)

        resp.media = {
            "container_id": container_id,
            "range": range_key,
            "resolution": store.RANGES[range_key]["resolution"],
            "limit": limit,
            "points": points,
        }
