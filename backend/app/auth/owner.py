"""Owner authentication.

Verifies Supabase-compatible access tokens (HS256, ``aud=authenticated``,
``role=authenticated``) and checks that the token's subject is the single
configured owner. Fails closed: if authentication is not configured, owner
endpoints return 503 instead of becoming open.

Error messages are deliberately generic so they do not reveal why a token
was rejected.
"""

from dataclasses import dataclass
from uuid import UUID

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import Settings

JWT_ALGORITHMS = ["HS256"]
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


def verify_owner_token(token: str, settings: Settings) -> Owner:
    if not settings.owner_auth_configured:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Owner authentication is not configured.",
        )

    decode_kwargs: dict = {
        "algorithms": JWT_ALGORITHMS,
        "audience": settings.auth_jwt_audience,
        "leeway": CLOCK_SKEW_SECONDS,
        "options": {"require": ["exp", "sub", "aud"]},
    }
    if settings.auth_jwt_issuer:
        decode_kwargs["issuer"] = settings.auth_jwt_issuer

    try:
        claims = jwt.decode(
            token, settings.auth_jwt_secret.get_secret_value(), **decode_kwargs
        )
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
    settings: Settings = request.app.state.settings
    if not settings.owner_auth_configured:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Owner authentication is not configured.",
        )
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise _unauthorized()
    return verify_owner_token(credentials.credentials, settings)
