"""Database scoping for strict business isolation and owner portfolio views.

Two explicit, transaction-local scope modes exist:
  1. ``business_scope(session, business_id)``:
     Restricts all reads and writes to a single business. On PostgreSQL this
     sets ``app.scope_mode = 'business'`` and ``app.current_business_id`` for
     Row-Level Security. In Python it also provides scoped query/write helpers
     that enforce ``business_id`` identically on SQLite.
  2. ``owner_portfolio_scope(session, owner=owner)``:
     Explicitly authorised owner-level view across all businesses. Requires a
     verified ``Owner`` instance. On PostgreSQL this sets
     ``app.scope_mode = 'owner_all'`` for the current transaction.

When neither scope is active on PostgreSQL, RLS policies fail closed (zero
rows visible, writes rejected). Both context managers reset the PostgreSQL
session settings on exit so scope never leaks to later statements.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, TypeVar
from uuid import UUID

from sqlalchemy import Select, select, text
from sqlalchemy.orm import Session

from app.auth.owner import Owner

ModelT = TypeVar("ModelT")


class CrossBusinessAccessError(PermissionError):
    """Raised when an operation attempts to access or write another business's data."""


def _is_postgres(session: Session) -> bool:
    bind = session.get_bind()
    return bind is not None and bind.dialect.name == "postgresql"


def _get_pg_scope(session: Session) -> tuple[str, str]:
    if not _is_postgres(session):
        return ("", "")
    row = session.execute(
        text(
            "SELECT COALESCE(current_setting('app.scope_mode', true), ''), "
            "COALESCE(current_setting('app.current_business_id', true), '')"
        )
    ).one()
    return (str(row[0]), str(row[1]))


def _set_pg_scope(session: Session, *, mode: str, business_id: str) -> None:
    if not _is_postgres(session):
        return
    session.execute(
        text(
            "SELECT set_config('app.scope_mode', :mode, true), "
            "set_config('app.current_business_id', :business_id, true)"
        ),
        {"mode": mode, "business_id": business_id},
    )


def _restore_pg_scope(session: Session, *, mode: str, business_id: str) -> None:
    if not _is_postgres(session) or not session.in_transaction():
        return
    try:
        _set_pg_scope(session, mode=mode, business_id=business_id)
    except Exception:
        # If the transaction is already aborted, PostgreSQL rolls back the
        # transaction-local settings automatically when rolled back.
        pass


class BusinessScopedSession:
    """Thin guard around a SQLAlchemy Session pinned to one ``business_id``."""

    def __init__(self, session: Session, business_id: UUID) -> None:
        self.session = session
        self.business_id = business_id

    def _require_business_model(self, model: type[Any]) -> None:
        if not hasattr(model, "business_id"):
            raise TypeError(f"{model.__name__} is not a business-scoped model")

    def select(self, model: type[ModelT]) -> Select[tuple[ModelT]]:
        self._require_business_model(model)
        return select(model).where(model.business_id == self.business_id)

    def get(self, model: type[ModelT], entity_id: UUID) -> ModelT | None:
        self._require_business_model(model)
        stmt = select(model).where(
            model.id == entity_id,
            model.business_id == self.business_id,
        )
        return self.session.execute(stmt).scalar_one_or_none()

    def add(self, obj: Any) -> Any:
        self._require_business_model(type(obj))
        if obj.business_id is None:
            obj.business_id = self.business_id
        elif obj.business_id != self.business_id:
            raise CrossBusinessAccessError(
                f"Cannot write {type(obj).__name__} for business {obj.business_id} "
                f"inside scope for business {self.business_id}"
            )
        self.session.add(obj)
        return obj


@contextmanager
def business_scope(session: Session, business_id: UUID) -> Iterator[BusinessScopedSession]:
    """Enter a strict single-business scope for the current transaction."""
    if not isinstance(business_id, UUID):
        business_id = UUID(str(business_id))
    prev_mode, prev_bid = _get_pg_scope(session)
    _set_pg_scope(session, mode="business", business_id=str(business_id))
    try:
        yield BusinessScopedSession(session, business_id)
    finally:
        _restore_pg_scope(session, mode=prev_mode, business_id=prev_bid)


@contextmanager
def owner_portfolio_scope(session: Session, *, owner: Owner) -> Iterator[Session]:
    """Enter an explicitly authorised owner-level portfolio scope across all businesses."""
    if not isinstance(owner, Owner) or not owner.user_id:
        raise TypeError("owner_portfolio_scope requires an authenticated Owner instance")
    prev_mode, prev_bid = _get_pg_scope(session)
    _set_pg_scope(session, mode="owner_all", business_id="")
    try:
        yield session
    finally:
        _restore_pg_scope(session, mode=prev_mode, business_id=prev_bid)
