import falcon

# sentinel for routes that are deliberately reachable without a session, distinct from None
PUBLIC = object()

# distinguishes "resource never declared auth" from "resource declared it as something falsy"
_MISSING = object()


# resources declare intent readably: auth = requires_roles("admin")
def requires_roles(*roles):
    return {"roles": set(roles)}


# one uri can need different roles per verb, so a read stays open to both roles while writes stay admin only
def per_method(**rules):
    return {"methods": {method.upper(): rule for method, rule in rules.items()}}


# authorization lives here so a new resource cannot quietly ship without an access decision
class AuthzMiddleware:
    async def process_resource(self, req, resp, resource, params):
        auth = getattr(resource, "auth", _MISSING)

        # fail closed, a forgotten declaration is a bug in our code and not an open door
        if auth is _MISSING:
            raise falcon.HTTPInternalServerError(description="resource missing auth declaration")

        if auth is PUBLIC:
            return

        # a per-method declaration narrows to the rule for this verb, an undeclared verb is a forgotten decision
        if isinstance(auth, dict) and "methods" in auth:
            auth = auth["methods"].get(req.method)
            if auth is None:
                raise falcon.HTTPMethodNotAllowed(
                    sorted(getattr(resource, "auth")["methods"].keys())
                )

        # anything that is neither PUBLIC nor a role set is malformed, so refuse it rather than guess
        if not isinstance(auth, dict) or "roles" not in auth:
            raise falcon.HTTPInternalServerError(description="resource has invalid auth declaration")

        user = getattr(req.context, "user", None)
        if user is None:
            raise falcon.HTTPUnauthorized(description="authentication required")

        if user["role"] not in auth["roles"]:
            raise falcon.HTTPForbidden(description="insufficient role")
