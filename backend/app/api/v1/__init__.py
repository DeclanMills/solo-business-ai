from fastapi import APIRouter

from app.api.v1 import businesses, health, portfolio, system

router = APIRouter(prefix="/api/v1")
router.include_router(health.router)
router.include_router(system.router)
router.include_router(businesses.router)
router.include_router(portfolio.router)
