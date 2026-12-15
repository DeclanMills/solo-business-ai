"""Standalone PostgreSQL-backed background worker (Milestone 8).

Runs the Portfolio Manager orchestrator continuously without the dashboard or
API being open. All state lives in the database, so the worker can be stopped
and restarted at any time; it simply picks up the next runnable task.

Usage (from ``solo-business-ai/backend``)::

    python -m app.agents.worker            # run until Ctrl+C / SIGTERM
    python -m app.agents.worker --once     # run a single tick and exit
    python -m app.agents.worker --max-ticks 10

The worker:
* respects the global emergency stop and ``AGENT_EXECUTION_ENABLED`` on every tick,
* stops at the Approval Inbox (tasks wait in ``awaiting_approval``) and resumes
  downstream work automatically once the owner approves,
* enforces daily/monthly/per-task AI spend caps and loop-prevention limits,
* never performs external actions.
"""

import argparse
import logging
import signal
import sys
import threading
from collections.abc import Callable

from sqlalchemy.orm import Session, sessionmaker

from app.agents.models import AgentModelClient
from app.agents.orchestrator import TickResult, run_orchestrator_tick
from app.auth.owner import Owner
from app.config import Settings, get_settings
from app.db.session import create_db_engine, create_session_factory

logger = logging.getLogger("solo_business_ai.worker")


class WorkerConfigurationError(RuntimeError):
    pass


def worker_owner(settings: Settings) -> Owner:
    if settings.owner_user_id is None:
        raise WorkerConfigurationError(
            "OWNER_USER_ID must be set so the worker can act on the owner's portfolio."
        )
    return Owner(user_id=str(settings.owner_user_id))


def run_worker_once(
    session_factory: sessionmaker[Session],
    settings: Settings,
    *,
    model_client: AgentModelClient | None = None,
) -> TickResult:
    """Run exactly one orchestrator tick in a fresh session."""
    owner = worker_owner(settings)
    session = session_factory()
    try:
        return run_orchestrator_tick(session, settings, owner=owner, model_client=model_client)
    except Exception as exc:  # keep the loop alive; the DB state is the source of truth
        session.rollback()
        logger.exception("Worker tick failed")
        return TickResult(status="error", message=f"{type(exc).__name__}: {exc}")
    finally:
        session.close()


def run_worker_loop(
    session_factory: sessionmaker[Session],
    settings: Settings,
    *,
    stop_event: threading.Event,
    max_ticks: int | None = None,
    model_client: AgentModelClient | None = None,
    on_tick: Callable[[TickResult], None] | None = None,
) -> int:
    """Loop until ``stop_event`` is set (or ``max_ticks`` reached). Returns ticks run."""
    ticks = 0
    while not stop_event.is_set():
        result = run_worker_once(session_factory, settings, model_client=model_client)
        ticks += 1
        if on_tick is not None:
            on_tick(result)
        logger.info("tick %s: %s — %s", ticks, result.status, result.message)
        if max_ticks is not None and ticks >= max_ticks:
            break
        # Work immediately while there is work; otherwise wait for the poll interval.
        if result.status != "ran":
            stop_event.wait(settings.worker_poll_interval_seconds)
    return ticks


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Solo Business AI background worker")
    parser.add_argument("--once", action="store_true", help="Run one tick and exit")
    parser.add_argument("--max-ticks", type=int, default=None, help="Stop after N ticks")
    args = parser.parse_args(argv)

    settings = get_settings()
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        worker_owner(settings)
    except WorkerConfigurationError as exc:
        logger.error(str(exc))
        return 2

    engine = create_db_engine(settings)
    session_factory = create_session_factory(engine)
    stop_event = threading.Event()

    def _request_stop(signum, _frame):  # pragma: no cover - signal handling
        logger.info("Received signal %s; stopping after the current tick.", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _request_stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _request_stop)

    logger.info(
        "Worker started (provider=%s, poll=%ss, stuck_grace=%ss, daily cap=$%s, monthly cap=$%s, standing auto-handover=%s)",
        settings.agent_provider,
        settings.worker_poll_interval_seconds,
        settings.stuck_task_grace_seconds,
        settings.daily_ai_cost_limit_usd,
        settings.monthly_ai_cost_limit_usd,
        settings.standing_auto_handover_enabled,
    )
    try:
        max_ticks = 1 if args.once else args.max_ticks
        run_worker_loop(session_factory, settings, stop_event=stop_event, max_ticks=max_ticks)
    finally:
        engine.dispose()
    logger.info("Worker stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
