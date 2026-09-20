import os
import urllib.parse

import requests

GOOGLE_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v3/userinfo"

# google can hang; without a timeout a stalled call would tie up a worker indefinitely
HTTP_TIMEOUT_SECONDS = 10


# read config per call rather than at import time so tests and reloads see current env
def _client_config():
    return (
        os.environ.get("GOOGLE_OAUTH_CLIENT_ID", ""),
        os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", ""),
        os.environ.get("GOOGLE_OAUTH_REDIRECT_URI", ""),
    )


def build_authorize_url(state):
    client_id, _, redirect_uri = _client_config()
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        # forces account choice instead of silently reusing a signed-in google session
        "prompt": "select_account",
    }
    return GOOGLE_AUTHORIZE_URL + "?" + urllib.parse.urlencode(params)


def exchange_code_for_tokens(code):
    client_id, client_secret, redirect_uri = _client_config()
    response = requests.post(
        GOOGLE_TOKEN_URL,
        data={
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        },
        timeout=HTTP_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return response.json()


def fetch_userinfo(access_token):
    response = requests.get(
        GOOGLE_USERINFO_URL,
        headers={"Authorization": "Bearer " + access_token},
        timeout=HTTP_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    payload = response.json()
    return {
        "sub": payload.get("sub"),
        "email": payload.get("email"),
        # google marks unverified addresses, and our whole invite model keys on email
        "email_verified": payload.get("email_verified", False),
        "name": payload.get("name"),
        "picture": payload.get("picture"),
    }
