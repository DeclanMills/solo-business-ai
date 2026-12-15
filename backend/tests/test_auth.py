from datetime import timedelta

import jwt
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from tests.conftest import OTHER_USER_ID, auth_header, make_token

URL = "/api/v1/system/emergency-stop"


def test_missing_token_is_rejected(client):
    response = client.get(URL)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


def test_valid_owner_token_is_accepted(client, owner_headers):
    assert client.get(URL, headers=owner_headers).status_code == 200


def test_non_owner_user_is_forbidden(client):
    response = client.get(URL, headers=auth_header(make_token(sub=OTHER_USER_ID)))
    assert response.status_code == 403


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(make_token(secret="wrong-secret-" + "y" * 32), id="bad-signature"),
        pytest.param(make_token(expires_in=timedelta(minutes=-10)), id="expired"),
        pytest.param(make_token(audience="anon"), id="wrong-audience"),
        pytest.param(make_token(audience=None), id="missing-audience"),
        pytest.param(make_token(sub=None), id="missing-subject"),
        pytest.param(make_token(sub="not-a-uuid"), id="non-uuid-subject"),
        pytest.param(make_token(role="anon"), id="anon-role"),
        pytest.param(make_token(role="service_role"), id="service-role"),
        pytest.param(make_token(role=None), id="missing-role"),
        pytest.param("not.a.jwt", id="garbage"),
    ],
)
def test_invalid_tokens_are_rejected(client, token):
    assert client.get(URL, headers=auth_header(token)).status_code == 401


def test_unsigned_alg_none_token_is_rejected(client):
    from tests.conftest import OWNER_ID

    token = jwt.encode(
        {"sub": str(OWNER_ID), "aud": "authenticated", "role": "authenticated", "exp": 9999999999},
        key=None,
        algorithm="none",
    )
    assert client.get(URL, headers=auth_header(token)).status_code == 401


def test_non_bearer_scheme_is_rejected(client):
    response = client.get(URL, headers={"Authorization": f"Basic {make_token()}"})
    assert response.status_code == 401


def test_issuer_is_enforced_when_configured(make_settings, migrated_db):
    app = create_app(make_settings(auth_jwt_issuer="https://example.supabase.co/auth/v1"))
    with TestClient(app) as c:
        assert c.get(URL, headers=auth_header(make_token())).status_code == 401
        good = make_token(iss="https://example.supabase.co/auth/v1")
        assert c.get(URL, headers=auth_header(good)).status_code == 200


def test_fails_closed_when_owner_auth_not_configured(make_settings, migrated_db):
    app = create_app(make_settings(auth_jwt_secret=None, owner_user_id=None))
    with TestClient(app) as c:
        assert c.get(URL, headers=auth_header(make_token())).status_code == 503
        response = c.post(
            f"{URL}/clear",
            json={"reason": "Trying to clear without auth configured"},
            headers=auth_header(make_token()),
        )
        assert response.status_code == 503
