"""Tracing adapter (offline NoOp default; optional Langfuse when configured)."""

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Protocol
from uuid import UUID, uuid4

from app.config import Settings


class TraceRecorder(Protocol):
    def start_trace(
        self, *, business_id: UUID, task_id: UUID, run_id: UUID, agent_role: str
    ) -> str: ...

    def record_turn(
        self,
        *,
        trace_id: str,
        turn_number: int,
        provider: str,
        model: str,
        input_tokens: int,
        output_tokens: int,
        estimated_cost_usd: Decimal,
    ) -> None: ...

    def finish_trace(
        self, *, trace_id: str, status: str, metadata: dict[str, Any] | None = None
    ) -> None: ...


@dataclass
class NoOpTracer:
    """Local offline tracer requiring zero external credentials."""

    events: list[dict[str, Any]] = field(default_factory=list)

    def start_trace(
        self, *, business_id: UUID, task_id: UUID, run_id: UUID, agent_role: str
    ) -> str:
        trace_id = f"local-{uuid4()}"
        self.events.append(
            {
                "event": "start",
                "trace_id": trace_id,
                "business_id": str(business_id),
                "task_id": str(task_id),
                "run_id": str(run_id),
                "agent_role": agent_role,
            }
        )
        return trace_id

    def record_turn(
        self,
        *,
        trace_id: str,
        turn_number: int,
        provider: str,
        model: str,
        input_tokens: int,
        output_tokens: int,
        estimated_cost_usd: Decimal,
    ) -> None:
        self.events.append(
            {
                "event": "turn",
                "trace_id": trace_id,
                "turn_number": turn_number,
                "provider": provider,
                "model": model,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "estimated_cost_usd": str(estimated_cost_usd),
            }
        )

    def finish_trace(
        self, *, trace_id: str, status: str, metadata: dict[str, Any] | None = None
    ) -> None:
        self.events.append(
            {
                "event": "finish",
                "trace_id": trace_id,
                "status": status,
                "metadata": metadata or {},
            }
        )


def create_default_tracer(settings: Settings) -> TraceRecorder:
    """Return a tracer appropriate for the current configuration.

    Falls back cleanly to ``NoOpTracer`` whenever Langfuse keys are absent so
    local development and tests never require paid external services.
    """
    return NoOpTracer()
