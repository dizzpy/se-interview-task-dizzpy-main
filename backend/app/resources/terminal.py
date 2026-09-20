import asyncio
import threading
import time

import falcon

from app.db.repos import audit
from app.db.sqlite import get_connection
from app.middleware.authz import requires_roles
from app.resources.containers import LXD_ERRORS, load_accessible, translate_lxd_error
from app.services import lxd_client, terminal_policy

RATE_LIMIT_CALLS = 10
RATE_LIMIT_WINDOW_SECONDS = 60

OUTPUT_LIMIT_BYTES = 64 * 1024
TRUNCATION_NOTICE = "\n[output truncated at 64KB]"

# a backstop only, the real limit is the timeout wrapper lxd_client puts around the argv inside the container
EXEC_BACKSTOP_SECONDS = lxd_client.EXEC_TIMEOUT_SECONDS + 5

# in-memory rather than a table, an exec budget is per-process runtime state and does not need to survive a restart
_recent_calls = {}
_recent_calls_lock = threading.Lock()


# a rolling window rather than fixed buckets, so ten calls at 59s cannot be followed by ten more at 61s
def _rate_limited(user_id, now=None):
    now = now if now is not None else time.monotonic()

    with _recent_calls_lock:
        calls = [
            at for at in _recent_calls.get(user_id, []) if now - at < RATE_LIMIT_WINDOW_SECONDS
        ]

        if len(calls) >= RATE_LIMIT_CALLS:
            _recent_calls[user_id] = calls
            return True

        calls.append(now)
        _recent_calls[user_id] = calls
        return False


# truncation is announced rather than silent, a caller must never mistake a cut-off result for the whole output
def _cap(text):
    if not text:
        return ""

    encoded = text.encode("utf-8", "replace")
    if len(encoded) <= OUTPUT_LIMIT_BYTES:
        return text

    return encoded[:OUTPUT_LIMIT_BYTES].decode("utf-8", "ignore") + TRUNCATION_NOTICE


class ContainerExec:
    auth = requires_roles("admin", "user")

    async def on_post(self, req, resp, container_id):
        user = req.context.user
        body = await req.get_media()

        conn = get_connection()
        try:
            # resolved by database id, never by a name the client supplied, so no name string can reach pylxd
            row = load_accessible(conn, container_id, user)

            if _rate_limited(user["id"]):
                raise falcon.HTTPTooManyRequests(
                    description=f"at most {RATE_LIMIT_CALLS} commands per minute",
                    retry_after=RATE_LIMIT_WINDOW_SECONDS,
                )

            try:
                argv = terminal_policy.validate(body.get("command"))
            except terminal_policy.CommandRejected as exc:
                self._audit_rejection(conn, req, user, container_id, body, exc)
                raise falcon.HTTPBadRequest(
                    title="command rejected", description=exc.reason
                ) from exc

            result = await self._execute(row["lxd_name"], argv)

            audit.record(
                conn,
                user["id"],
                "container.exec",
                "container",
                container_id,
                details={"argv": argv, "exit_code": result["exit_code"]},
                ip=req.remote_addr,
            )

            resp.media = {
                "container_id": container_id,
                "argv": argv,
                "exit_code": result["exit_code"],
                "stdout": _cap(result["stdout"]),
                "stderr": _cap(result["stderr"]),
            }
        finally:
            conn.close()

    async def _execute(self, lxd_name, argv):
        try:
            client = await asyncio.to_thread(lxd_client.get_client)
            return await asyncio.wait_for(
                asyncio.to_thread(lxd_client.exec_in_instance, client, lxd_name, argv),
                EXEC_BACKSTOP_SECONDS,
            )
        except asyncio.TimeoutError as exc:
            raise falcon.HTTPGatewayTimeout(
                description=f"the command did not finish within {EXEC_BACKSTOP_SECONDS} seconds"
            ) from exc
        except LXD_ERRORS as exc:
            raise translate_lxd_error(exc) from exc

    # a refused command is recorded too, an attempt to run something off the allowlist is worth seeing in the trail
    def _audit_rejection(self, conn, req, user, container_id, body, exc):
        audit.record(
            conn,
            user["id"],
            "container.exec.rejected",
            "container",
            container_id,
            details={"command": str(body.get("command"))[:512], "reason": exc.reason},
            ip=req.remote_addr,
        )
