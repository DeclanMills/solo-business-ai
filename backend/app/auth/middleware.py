"""Supabase JWT verification middleware.

Enforces owner authentication across all protected ``/api/v1`` routes before
route handlers execute, while keeping public liveness and dev-docs routes open.
"""

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app.auth.owner import verify_owner_token

PUBLIC_PATHS = frozenset({"/api/v1/health", "/docs", "/openapi.json"})


class SupabaseJWTMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if not path.startswith("/api/v1/") or path in PUBLIC_PATHS:
            return await call_next(request)

        settings = request.app.state.settings
        if not settings.owner_auth_configured:
            return JSONResponse(
                status_code=503,
                content={"detail": "Owner authentication is not configured."},
            )

        auth_header = request.headers.get("authorization")
        if not auth_header:
            return JSONResponse(
                status_code=401,
                content={"detail": "Invalid or missing credentials."},
                headers={"WWW-Authenticate": "Bearer"},
            )

        parts = auth_header.split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
            return JSONResponse(
                status_code=401,
                content={"detail": "Invalid or missing credentials."},
                headers={"WWW-Authenticate": "Bearer"},
            )

        try:
            owner = verify_owner_token(parts[1].strip(), settings)
        except HTTPException as exc:
            return JSONResponse(
                status_code=exc.status_code,
                content={"detail": exc.detail},
                headers=exc.headers,
            )

        request.state.owner = owner
        return await call_next(request)
