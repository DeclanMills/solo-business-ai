"""Owner authentication (Supabase-compatible HS256 and optional JWKS JWTs).

Verifies Supabase access tokens (``aud=authenticated``, ``role=authenticated``)
and checks that the token's subject is the single configured owner. Fails
closed: if authentication is not configured, owner endpoints return 503
instead of becoming open.

Error messages are deliberately generic so they do not reveal why a token
was rejected.
"""

from dataclasses import dataclass
from functools import lru_cache
from uuid import UUID

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import Settings

HS_ALGORITHMS = ["HS256"]
JWKS_ALGORITHMS = ["RS256", "ES256"]
CLOCK_SKEW_SECONDS = 30

_bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class Owner:
    user_id: str


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or missing credentials.",
        headers={"WWW-Authenticate": "Bearer"},
    )


@lru_cache(maxsize=4)
def _get_jwks_client(jwks_url: str) -> jwt.PyJWKClient:
    return jwt.PyJWKClient(jwks_url)


def _decode_token(token: str, settings: Settings) -> dict:
    base_kwargs: dict = {
        "audience": settings.auth_jwt_audience,
        "leeway": CLOCK_SKEW_SECONDS,
        "options": {"require": ["exp", "sub", "aud"]},
    }
    if settings.auth_jwt_issuer:
        base_kwargs["issuer"] = settings.auth_jwt_issuer

    # Inspect unverified header to reject alg=none early and pick verifier.
    header = jwt.get_unverified_header(token)
    alg = header.get("alg")
    if not isinstance(alg, str) or alg.lower() == "none":
        raise jwt.InvalidAlgorithmError("Unsigned tokens are not accepted.")

    if alg in HS_ALGORITHMS and settings.auth_jwt_secret is not None:
        return jwt.decode(
            token,
            settings.auth_jwt_secret.get_secret_value(),
            algorithms=HS_ALGORITHMS,
            **base_kwargs,
        )

    if alg in JWKS_ALGORITHMS and settings.auth_jwks_url is not None:
        signing_key = _get_jwks_client(settings.auth_jwks_url).get_signing_key_from_jwt(token)
        return jwt.decode(
            token,
            signing_key.key,
            algorithms=JWKS_ALGORITHMS,
            **base_kwargs,
        )

    raise jwt.InvalidAlgorithmError("Token algorithm is not enabled.")


def verify_owner_token(token: str, settings: Settings) -> Owner:
    if not settings.owner_auth_configured:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Owner authentication is not configured.",
        )

    try:
        claims = _decode_token(token, settings)
    except jwt.PyJWTError:
        raise _unauthorized() from None

    if claims.get("role") != "authenticated":
        raise _unauthorized()

    try:
        subject = UUID(str(claims["sub"]))
    except (ValueError, TypeError):
        raise _unauthorized() from None

    if subject != settings.owner_user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Owner access required."
        )
    return Owner(user_id=str(subject))


def require_owner(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> Owner:
    existing = getattr(request.state, "owner", None)
    if isinstance(existing, Owner):
        return existing

    settings: Settings = request.app.state.settings
    if not settings.owner_auth_configured:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Owner authentication is not configured.",
        )
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise _unauthorized()
    return verify_owner_token(credentials.credentials, settings)
