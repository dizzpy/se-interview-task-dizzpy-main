import asyncio
import os
import secrets

import falcon
import requests

from app.db.repos.sessions import create_session, delete_session
from app.db.repos.users import (
    activate_user,
    count_admins,
    create_bootstrap_admin,
    get_by_email,
    promote_to_admin,
)
from app.db.sqlite import get_connection
from app.middleware.authz import PUBLIC, requires_roles
from app.services.oauth import build_authorize_url, exchange_code_for_tokens, fetch_userinfo

SESSION_COOKIE_NAME = "session_id"
STATE_COOKIE_NAME = "oauth_state"

# the state cookie only has to survive one round trip to google
STATE_COOKIE_MAX_AGE = 600
SESSION_COOKIE_MAX_AGE = 7 * 24 * 60 * 60


def _dashboard_url(path=""):
    base = os.environ.get("DASHBOARD_BASE_URL", "http://localhost:4321").rstrip("/")
    return base + path


# secure is on unless we are bound to loopback for local http development
def _cookie_secure():
    return os.environ.get("BACKEND_HOST", "") not in ("localhost", "127.0.0.1")


def _redirect(resp, location):
    resp.status = falcon.HTTP_302
    resp.location = location


class Login:
    auth = PUBLIC

    async def on_get(self, req, resp):
        state = secrets.token_urlsafe(16)

        # lax rather than strict, the cookie has to survive google redirecting the browser back
        resp.set_cookie(
            STATE_COOKIE_NAME,
            state,
            max_age=STATE_COOKIE_MAX_AGE,
            path="/",
            http_only=True,
            secure=_cookie_secure(),
            same_site="Lax",
        )
        _redirect(resp, build_authorize_url(state))


class Callback:
    auth = PUBLIC

    async def on_get(self, req, resp):
        code = req.get_param("code")
        state = req.get_param("state")
        cookie_values = req.get_cookie_values(STATE_COOKIE_NAME)
        expected_state = cookie_values[0] if cookie_values else None

        # the state cookie is single use, clear it whether or not this attempt succeeds
        resp.unset_cookie(STATE_COOKIE_NAME, path="/")

        # compare_digest keeps the check constant time and handles the missing value cases
        if not code or not state or not expected_state:
            raise falcon.HTTPBadRequest(description="missing authorization code or state")
        if not secrets.compare_digest(state, expected_state):
            raise falcon.HTTPBadRequest(description="oauth state mismatch")

        # requests is blocking, so it runs off the event loop to avoid stalling other requests
        try:
            tokens = await asyncio.to_thread(exchange_code_for_tokens, code)
            access_token = tokens.get("access_token")
            if not access_token:
                raise falcon.HTTPBadGateway(description="google did not return an access token")
            userinfo = await asyncio.to_thread(fetch_userinfo, access_token)
        except requests.RequestException:
            raise falcon.HTTPBadGateway(description="could not reach google to complete sign-in")

        email = userinfo.get("email")
        if not email:
            raise falcon.HTTPBadRequest(description="google account has no email address")

        # an unverified address could be claimed by someone who does not own it, and invites key on email
        if not userinfo.get("email_verified"):
            raise falcon.HTTPForbidden(description="google account email is not verified")

        conn = get_connection()
        try:
            user = self._resolve_user(conn, userinfo, email)
            if user is None:
                _redirect(resp, _dashboard_url("/not-invited"))
                return

            session_id = create_session(
                conn,
                user["id"],
                req.user_agent,
                req.remote_addr,
            )
        finally:
            conn.close()

        resp.set_cookie(
            SESSION_COOKIE_NAME,
            session_id,
            max_age=SESSION_COOKIE_MAX_AGE,
            path="/",
            http_only=True,
            secure=_cookie_secure(),
            same_site="Lax",
        )
        _redirect(resp, _dashboard_url("/"))

    # returns the user to sign in, or None when the account was never invited
    def _resolve_user(self, conn, userinfo, email):
        existing = get_by_email(conn, email)
        bootstrap_email = os.environ.get("BOOTSTRAP_ADMIN_EMAIL", "")

        if bootstrap_email and email == bootstrap_email and count_admins(conn) == 0:
            if existing is None:
                existing = create_bootstrap_admin(conn, email)
            elif existing["role"] != "admin":
                existing = promote_to_admin(conn, existing["id"])
            return activate_user(
                conn,
                existing["id"],
                userinfo.get("sub"),
                userinfo.get("name"),
                userinfo.get("picture"),
            )

        # signing in never creates a row, an uninvited account leaves no trace in the database
        if existing is None or existing["status"] not in ("invited", "active"):
            return None

        return activate_user(
            conn,
            existing["id"],
            userinfo.get("sub"),
            userinfo.get("name"),
            userinfo.get("picture"),
        )


class Me:
    auth = requires_roles("admin", "user")

    async def on_get(self, req, resp):
        user = req.context.user
        resp.media = {
            "id": user["id"],
            "email": user["email"],
            "name": user["name"],
            "role": user["role"],
        }


class Logout:
    auth = requires_roles("admin", "user")

    async def on_post(self, req, resp):
        conn = get_connection()
        try:
            delete_session(conn, req.context.session_id)
        finally:
            conn.close()

        resp.unset_cookie(SESSION_COOKIE_NAME, path="/")
        resp.status = falcon.HTTP_204
