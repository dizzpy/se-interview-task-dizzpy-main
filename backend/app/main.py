import falcon.asgi

from app.middleware.authn import AuthnMiddleware
from app.middleware.authz import PUBLIC, AuthzMiddleware
from app.middleware.cors import CorsMiddleware
from app.resources.auth import Callback, Login, Logout, Me
from app.resources.containers import ContainerCollection, ContainerItem
from app.resources.host import HostCapacity
from app.resources.metrics import ContainerHistory, MetricsLatest
from app.resources.terminal import ContainerExec
from app.resources.users import (
    ContainerAccessCollection,
    ContainerAccessItem,
    Usage,
    UserCollection,
    UserInvite,
    UserItem,
)


# root health check resource, confirms the api process is alive
class Health:
    auth = PUBLIC

    async def on_get(self, req, resp):
        resp.media = {"status": "ok"}


# cors runs first so it can answer a preflight, then authn resolves the user and authz decides on that result
app = falcon.asgi.App(middleware=[CorsMiddleware(), AuthnMiddleware(), AuthzMiddleware()])

app.add_route("/health", Health())
app.add_route("/auth/google/login", Login())
app.add_route("/auth/google/callback", Callback())
app.add_route("/auth/me", Me())
app.add_route("/auth/logout", Logout())
app.add_route("/host/capacity", HostCapacity())
app.add_route("/containers", ContainerCollection())
app.add_route("/containers/{container_id:int}", ContainerItem())
app.add_route("/containers/{container_id:int}/history", ContainerHistory())
app.add_route("/containers/{container_id:int}/exec", ContainerExec())
app.add_route("/containers/{container_id:int}/access", ContainerAccessCollection())
app.add_route("/containers/{container_id:int}/access/{user_id:int}", ContainerAccessItem())
app.add_route("/metrics/latest", MetricsLatest())
app.add_route("/users", UserCollection())
app.add_route("/users/invite", UserInvite())
app.add_route("/users/{user_id:int}", UserItem())
app.add_route("/usage", Usage())
