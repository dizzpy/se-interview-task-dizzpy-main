import os

ALLOWED_METHODS = "GET, POST, PATCH, DELETE, OPTIONS"
ALLOWED_HEADERS = "Content-Type"

# preflight results are cacheable, ten minutes keeps the extra round trip off every write the dashboard makes
MAX_AGE_SECONDS = "600"


# the dashboard is a separate origin from the api, so exactly one origin is allowed and it is never a wildcard
def allowed_origin():
    return os.environ.get("DASHBOARD_BASE_URL", "http://localhost:4321").rstrip("/")


# session cookies only travel cross-origin when the response names the origin explicitly and allows credentials
class CorsMiddleware:
    async def process_request(self, req, resp):
        origin = req.get_header("Origin")
        if origin is None or origin != allowed_origin():
            return

        resp.set_header("Access-Control-Allow-Origin", origin)
        resp.set_header("Access-Control-Allow-Credentials", "true")

        # a proxy must not serve one origin's response to another, the reply varies by request origin
        resp.set_header("Vary", "Origin")

        # a preflight carries no cookie, so it has to be answered here before authn and authz reject it
        if req.method == "OPTIONS":
            resp.set_header("Access-Control-Allow-Methods", ALLOWED_METHODS)
            resp.set_header("Access-Control-Allow-Headers", ALLOWED_HEADERS)
            resp.set_header("Access-Control-Max-Age", MAX_AGE_SECONDS)
            resp.complete = True
