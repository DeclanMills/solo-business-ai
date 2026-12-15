import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from app.db.models import AuditLog


def _count(session) -> int:
    return session.execute(select(func.count()).select_from(AuditLog)).scalar_one()


def test_audit_rows_cannot_be_updated(db_session):
    with pytest.raises(DBAPIError, match="append-only"):
        db_session.execute(text("UPDATE audit_logs SET event_type = 'tampered'"))
        db_session.commit()
    db_session.rollback()
    events = db_session.execute(select(AuditLog.event_type)).scalars().all()
    assert "tampered" not in events


def test_audit_rows_cannot_be_deleted(db_session):
    before = _count(db_session)
    with pytest.raises(DBAPIError, match="append-only"):
        db_session.execute(text("DELETE FROM audit_logs"))
        db_session.commit()
    db_session.rollback()
    assert _count(db_session) == before


def test_orm_update_of_audit_row_is_blocked(db_session):
    row = db_session.execute(select(AuditLog)).scalars().first()
    row.details = {"rewritten": True}
    with pytest.raises(DBAPIError, match="append-only"):
        db_session.commit()
    db_session.rollback()


def test_audit_table_cannot_be_truncated_on_postgres(db_session):
    if db_session.get_bind().dialect.name != "postgresql":
        pytest.skip("TRUNCATE protection is PostgreSQL-specific (SQLite has no TRUNCATE)")
    before = _count(db_session)
    with pytest.raises(DBAPIError, match="append-only"):
        db_session.execute(text("TRUNCATE audit_logs"))
        db_session.commit()
    db_session.rollback()
    assert _count(db_session) == before


def test_audit_rows_can_be_appended(db_session):
    before = _count(db_session)
    db_session.add(AuditLog(actor_type="system", event_type="test.append", details={}))
    db_session.commit()
    assert _count(db_session) == before + 1
