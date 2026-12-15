from fastapi import APIRouter

from app.api.v1 import (
    agent_runs,
    approvals,
    businesses,
    deliverables,
    finance,
    health,
    orchestrator,
    portfolio,
    products,
    storefront,
    system,
    tasks,
    websites,
)

router = APIRouter(prefix="/api/v1")
router.include_router(health.router)
router.include_router(system.router)
router.include_router(businesses.router)
router.include_router(products.router)
router.include_router(tasks.router)
router.include_router(approvals.router)
router.include_router(finance.router)
router.include_router(agent_runs.router)
router.include_router(deliverables.router)
router.include_router(portfolio.router)
router.include_router(orchestrator.router)
router.include_router(storefront.router)
router.include_router(websites.router)
