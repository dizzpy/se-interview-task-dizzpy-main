import pytest

from tests.conftest import cookie_for, make_user

ORIGIN = "http://localhost:4321"


@pytest.fixture(autouse=True)
def dashboard_origin(monkeypatch):
    monkeypatch.setenv("DASHBOARD_BASE_URL", ORIGIN)


# the preflight carries no cookie, so it has to be answered before authz gets a chance to reject it
def test_preflight_on_a_protected_route_succeeds_without_a_session(client):
    response = client.simulate_options("/containers", headers={"Origin": ORIGIN})

    assert response.status_code == 200
    assert response.headers["Access-Control-Allow-Origin"] == ORIGIN
    assert response.headers["Access-Control-Allow-Credentials"] == "true"
    assert "PATCH" in response.headers["Access-Control-Allow-Methods"]


def test_response_names_the_dashboard_origin_and_varies_on_it(client, db):
    user = make_user(db, "admin@example.com", role="admin")

    response = client.simulate_get(
        "/containers", headers={"Origin": ORIGIN}, cookies=cookie_for(db, user)
    )

    assert response.status_code == 200
    assert response.headers["Access-Control-Allow-Origin"] == ORIGIN
    assert response.headers["Vary"] == "Origin"


# an unknown origin gets no cors headers at all, so the browser refuses to hand it the response
def test_unknown_origin_is_not_allowed(client, db):
    user = make_user(db, "admin@example.com", role="admin")

    response = client.simulate_get(
        "/containers", headers={"Origin": "http://evil.example"}, cookies=cookie_for(db, user)
    )

    assert "Access-Control-Allow-Origin" not in response.headers


# a same-origin request has no Origin header and must not be given credentialed cors headers either
def test_request_without_an_origin_header_is_untouched(client):
    response = client.simulate_get("/health")

    assert response.status_code == 200
    assert "Access-Control-Allow-Origin" not in response.headers
