from app.main import app
from app.middleware.authz import PUBLIC, per_method, requires_roles

_MISSING = object()

VERBS = ("GET", "POST", "PATCH", "DELETE")


# walks the compiled router tree, intermediate path segments carry no resource of their own
def _registered_resources(router):
    found = []
    stack = list(router._roots)
    while stack:
        node = stack.pop()
        if node.resource is not None:
            found.append((node.uri_template, node.resource))
        stack.extend(node.children)
    return found


def _label(uri_template, resource, suffix=""):
    return f"{type(resource).__name__}{suffix} ({uri_template})"


# None is not our sentinel, PUBLIC is, so a resource left at None counts as undeclared
def undeclared_resources(resources):
    return [
        _label(uri, resource)
        for uri, resource in resources
        if getattr(resource, "auth", _MISSING) in (_MISSING, None)
    ]


def _is_role_rule(rule):
    return isinstance(rule, dict) and bool(rule.get("roles"))


# a per-method declaration is usable only if every verb it names carries a real role set of its own
def _is_usable(auth):
    if isinstance(auth, dict) and "methods" in auth:
        return bool(auth["methods"]) and all(_is_role_rule(rule) for rule in auth["methods"].values())
    return _is_role_rule(auth)


def unusable_declarations(resources):
    unusable = []
    for uri, resource in resources:
        auth = getattr(resource, "auth", _MISSING)
        if auth is PUBLIC or auth is _MISSING or auth is None:
            continue
        if not _is_usable(auth):
            unusable.append(_label(uri, resource))
    return unusable


# a verb implemented without a rule of its own would 405 in production, which is a silent loss of the endpoint
def undeclared_verbs(resources):
    undeclared = []
    for uri, resource in resources:
        auth = getattr(resource, "auth", _MISSING)
        if not isinstance(auth, dict) or "methods" not in auth:
            continue

        for verb in VERBS:
            if hasattr(resource, f"on_{verb.lower()}") and verb not in auth["methods"]:
                undeclared.append(_label(uri, resource, f".{verb}"))
    return undeclared


# this is the guard rail, a route added next month without an auth attribute fails here
def test_every_registered_resource_declares_auth():
    resources = _registered_resources(app._router)
    assert resources, "no routes registered, the coverage test would pass vacuously"

    assert not undeclared_resources(resources)


# a declaration only counts if authz can act on it, so check the shape too
def test_every_auth_declaration_has_a_usable_shape():
    assert not unusable_declarations(_registered_resources(app._router))


def test_every_implemented_verb_has_a_declaration():
    assert not undeclared_verbs(_registered_resources(app._router))


class ForgotAuth:
    async def on_get(self, req, resp):
        pass


class AuthLeftAtNone:
    auth = None


class MalformedAuth:
    auth = {"role": "admin"}


class EmptyMethodMap:
    auth = per_method()


# declares GET but implements DELETE too, which is exactly the mistake the verb guard exists to catch
class ForgotAVerb:
    auth = per_method(GET=requires_roles("admin"))

    async def on_get(self, req, resp):
        pass

    async def on_delete(self, req, resp):
        pass


class DeclaredEveryVerb:
    auth = per_method(GET=requires_roles("admin"), DELETE=requires_roles("admin"))

    async def on_get(self, req, resp):
        pass

    async def on_delete(self, req, resp):
        pass


# the guard rails are only worth having if they fail on a bad resource, so each one is shown catching one
def test_the_guard_catches_a_resource_with_no_auth_attribute():
    assert undeclared_resources([("/forgot", ForgotAuth())]) == ["ForgotAuth (/forgot)"]


def test_the_guard_catches_auth_left_at_none():
    assert undeclared_resources([("/none", AuthLeftAtNone())]) == ["AuthLeftAtNone (/none)"]


def test_the_guard_catches_a_misspelled_role_key():
    assert unusable_declarations([("/bad", MalformedAuth())]) == ["MalformedAuth (/bad)"]


def test_the_guard_catches_a_method_map_with_nothing_in_it():
    assert unusable_declarations([("/empty", EmptyMethodMap())]) == ["EmptyMethodMap (/empty)"]


def test_the_guard_catches_a_verb_that_was_never_declared():
    assert undeclared_verbs([("/partial", ForgotAVerb())]) == ["ForgotAVerb.DELETE (/partial)"]


# and it must stay quiet on a resource that did declare everything, or it would be noise rather than a guard
def test_the_verb_guard_passes_a_fully_declared_resource():
    assert undeclared_verbs([("/complete", DeclaredEveryVerb())]) == []
