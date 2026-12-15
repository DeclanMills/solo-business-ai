"""FastAPI application factory.

Run with:  uvicorn app.main:create_app --factory
The factory pattern means importing this module never reads configuration or
touches a database.
"""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app import __version__
from app.api.public import router as public_router
from app.api.site import router as site_router
from app.api.v1 import router as v1_router
from app.auth.middleware import SupabaseJWTMiddleware
from app.config import Settings, get_settings
from app.db.session import create_db_engine, create_session_factory
from app.websites.hosting import HostRoutingMiddleware


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    logging.basicConfig(level=settings.log_level.upper())

    engine = create_db_engine(settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        engine.dispose()

    is_production = settings.app_env == "production"
    app = FastAPI(
        title=settings.app_name,
        version=__version__,
        lifespan=lifespan,
        docs_url=None if is_production else "/docs",
        redoc_url=None,
        openapi_url=None if is_production else "/openapi.json",
    )
    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = create_session_factory(engine)
    app.add_middleware(SupabaseJWTMiddleware)
    app.include_router(v1_router)
    # Milestone 10: public storefront pages, Stripe webhook, buyer downloads.
    app.include_router(public_router)
    # Milestone 11: business websites at /s/<slug> and on custom domains. The
    # host middleware is added last so it runs first (outermost): requests on a
    # custom domain are confined to that business's /s/<slug> routes.
    app.include_router(site_router)
    app.add_middleware(HostRoutingMiddleware)
    return app
