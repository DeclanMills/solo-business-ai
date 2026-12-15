"""Mint a short-lived owner token for LOCAL DEVELOPMENT ONLY.

In production, owner tokens come from Supabase Auth. This helper lets you
call the owner-only endpoints locally without any external service. It
refuses to run unless APP_ENV=development.

Usage (from the backend/ directory):
    python -m app.cli.dev_token            # valid for 60 minutes
    python -m app.cli.dev_token --minutes 15
"""

import argparse
import sys
import uuid
from datetime import datetime, timedelta, timezone

import jwt

from app.config import Settings


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--minutes", type=int, default=60)
    args = parser.parse_args()

    settings = Settings()
    if settings.app_env != "development":
        print("Refusing: dev tokens can only be minted when APP_ENV=development.", file=sys.stderr)
        return 1
    if not settings.owner_auth_configured:
        print("Set AUTH_JWT_SECRET and OWNER_USER_ID in .env first.", file=sys.stderr)
        return 1
    if not 1 <= args.minutes <= 24 * 60:
        print("--minutes must be between 1 and 1440.", file=sys.stderr)
        return 1

    now = datetime.now(timezone.utc)
    claims = {
        "sub": str(settings.owner_user_id),
        "aud": settings.auth_jwt_audience,
        "role": "authenticated",
        "iat": now,
        "exp": now + timedelta(minutes=args.minutes),
        "jti": str(uuid.uuid4()),
    }
    if settings.auth_jwt_issuer:
        claims["iss"] = settings.auth_jwt_issuer
    print(jwt.encode(claims, settings.auth_jwt_secret.get_secret_value(), algorithm="HS256"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
