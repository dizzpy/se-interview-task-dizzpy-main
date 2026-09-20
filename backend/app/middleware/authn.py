from app.db.repos.sessions import get_session_user
from app.db.sqlite import get_connection

SESSION_COOKIE_NAME = "session_id"


# resolves who is asking and nothing else, rejecting is authz's job so the two stay separable
class AuthnMiddleware:
    async def process_resource(self, req, resp, resource, params):
        req.context.user = None
        req.context.session_id = None

        session_id = req.get_cookie_values(SESSION_COOKIE_NAME)
        if not session_id:
            return

        # a client can send several cookies of the same name, only the first is considered
        session_id = session_id[0]

        conn = get_connection()
        try:
            user = get_session_user(conn, session_id)
        finally:
            conn.close()

        if user is None:
            return

        req.context.user = user
        req.context.session_id = session_id
