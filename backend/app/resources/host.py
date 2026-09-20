import asyncio

import falcon

from app.middleware.authz import requires_roles
from app.services.lxd_client import LXDUnavailable, get_client, host_capacity


# both roles need this, an admin to see the whole host and a user to bound their own create form
class HostCapacity:
    auth = requires_roles("admin", "user")

    async def on_get(self, req, resp):
        try:
            # pylxd is blocking, calling it directly would stall the event loop for every other request
            client = await asyncio.to_thread(get_client)
            resp.media = await asyncio.to_thread(host_capacity, client)
        except LXDUnavailable as exc:
            # lxd being down is an upstream failure and not a bug in this request, so say so with a 503
            raise falcon.HTTPServiceUnavailable(description=str(exc)) from exc
