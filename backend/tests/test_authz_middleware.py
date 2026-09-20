import asyncio
import types

import falcon
import pytest

from app.middleware.authz import PUBLIC, AuthzMiddleware, per_method, requires_roles


class ResourceWithoutAuth:
    pass


class PublicResource:
    auth = PUBLIC


class AdminOnlyResource:
    auth = requires_roles("admin")


# the shape /containers uses, a read open to both roles and a write reserved for admins
class MixedResource:
    auth = per_method(
        GET=requires_roles("admin", "user"),
        POST=requires_roles("admin"),
    )


# minimal stand-in for a falcon request, authz only ever reads req.context.user and req.method
def make_request(user, method="GET"):
    req = types.SimpleNamespace()
    req.method = method
    req.context = types.SimpleNamespace()
    req.context.user = user
    return req


# process_resource is a coroutine because falcon's asgi app requires it, asyncio.run keeps tests dependency free
def run_authz(resource, user, method="GET"):
    middleware = AuthzMiddleware()
    request = make_request(user, method)
    asyncio.run(middleware.process_resource(request, None, resource, {}))


def test_missing_auth_attribute_is_a_server_error():
    with pytest.raises(falcon.HTTPInternalServerError):
        run_authz(ResourceWithoutAuth(), None)


def test_public_resource_allows_anonymous():
    run_authz(PublicResource(), None)


def test_public_resource_allows_signed_in_user():
    run_authz(PublicResource(), {"role": "user"})


def test_role_restricted_resource_rejects_anonymous():
    with pytest.raises(falcon.HTTPUnauthorized):
        run_authz(AdminOnlyResource(), None)


def test_role_restricted_resource_rejects_wrong_role():
    with pytest.raises(falcon.HTTPForbidden):
        run_authz(AdminOnlyResource(), {"role": "user"})


def test_role_restricted_resource_allows_correct_role():
    run_authz(AdminOnlyResource(), {"role": "admin"})


# auth = None is a common way to forget the declaration, it must not read as public
def test_none_auth_is_not_treated_as_public():
    resource = PublicResource()
    resource.auth = None
    with pytest.raises(falcon.HTTPInternalServerError):
        run_authz(resource, None)


def test_per_method_allows_a_user_to_read():
    run_authz(MixedResource(), {"role": "user"}, method="GET")


def test_per_method_refuses_the_same_user_a_write():
    with pytest.raises(falcon.HTTPForbidden):
        run_authz(MixedResource(), {"role": "user"}, method="POST")


def test_per_method_allows_an_admin_either_verb():
    run_authz(MixedResource(), {"role": "admin"}, method="GET")
    run_authz(MixedResource(), {"role": "admin"}, method="POST")


def test_per_method_still_rejects_anonymous():
    with pytest.raises(falcon.HTTPUnauthorized):
        run_authz(MixedResource(), None, method="GET")


# an undeclared verb is a forgotten decision, so it is refused rather than quietly falling through to the responder
def test_per_method_refuses_a_verb_it_never_declared():
    with pytest.raises(falcon.HTTPMethodNotAllowed):
        run_authz(MixedResource(), {"role": "admin"}, method="DELETE")
