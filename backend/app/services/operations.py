"""Business-scoped Products and Tasks services."""

from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID

from sqlalchemy.orm import Session

from app.auth.owner import Owner
from app.db.models import AuditLog, Product, Task
from app.db.scope import business_scope

MONEY_QUANTUM = Decimal("0.01")


class ResourceNotFoundError(LookupError):
    pass


def _quantize_money(value: Decimal) -> Decimal:
    return value.quantize(MONEY_QUANTUM)


# --- Products ---------------------------------------------------------------


def create_product(
    session: Session,
    *,
    business_id: UUID,
    owner: Owner,
    name: str,
    description: str | None = None,
    status: str = "idea",
    unit_price: Decimal | None = None,
    currency: str = "GBP",
) -> Product:
    now = datetime.now(timezone.utc)
    product = Product(
        business_id=business_id,
        name=name,
        description=description,
        status=status,
        unit_price=_quantize_money(unit_price) if unit_price is not None else None,
        currency=currency.upper(),
        created_at=now,
        updated_at=now,
    )
    try:
        with business_scope(session, business_id) as scoped:
            scoped.add(product)
            session.flush()
            scoped.add(
                AuditLog(
                    business_id=business_id,
                    actor_type="owner",
                    actor_id=owner.user_id,
                    event_type="product.created",
                    target_type="product",
                    target_id=str(product.id),
                    details={
                        "name": product.name,
                        "status": product.status,
                        "currency": product.currency,
                        "unit_price": (
                            str(product.unit_price) if product.unit_price is not None else None
                        ),
                    },
                    created_at=now,
                )
            )
            session.commit()
    except Exception:
        session.rollback()
        raise
    return product


def list_products(
    session: Session, *, business_id: UUID, status: str | None = None
) -> list[Product]:
    with business_scope(session, business_id) as scoped:
        stmt = scoped.select(Product).order_by(Product.created_at.asc(), Product.name.asc())
        if status is not None:
            stmt = stmt.where(Product.status == status)
        return list(session.execute(stmt).scalars().all())


def get_product(session: Session, *, business_id: UUID, product_id: UUID) -> Product:
    with business_scope(session, business_id) as scoped:
        product = scoped.get(Product, product_id)
        if product is None:
            raise ResourceNotFoundError("Product not found.")
        return product


def update_product(
    session: Session,
    *,
    business_id: UUID,
    owner: Owner,
    product_id: UUID,
    changes: dict,
) -> Product:
    now = datetime.now(timezone.utc)
    try:
        with business_scope(session, business_id) as scoped:
            product = scoped.get(Product, product_id)
            if product is None:
                raise ResourceNotFoundError("Product not found.")

            applied: dict[str, object] = {}
            for field in ("name", "description", "status", "unit_price", "currency"):
                if field not in changes:
                    continue
                val = changes[field]
                if field == "currency" and val is not None:
                    val = val.upper()
                elif field == "unit_price" and val is not None:
                    val = _quantize_money(val)
                setattr(product, field, val)
                applied[field] = str(val) if isinstance(val, Decimal) else val

            product.updated_at = now
            scoped.add(
                AuditLog(
                    business_id=business_id,
                    actor_type="owner",
                    actor_id=owner.user_id,
                    event_type="product.updated",
                    target_type="product",
                    target_id=str(product.id),
                    details={"changes": applied},
                    created_at=now,
                )
            )
            session.commit()
    except ResourceNotFoundError:
        session.rollback()
        raise
    except Exception:
        session.rollback()
        raise
    return product


# --- Tasks ------------------------------------------------------------------


def create_task(
    session: Session,
    *,
    business_id: UUID,
    owner: Owner,
    title: str,
    task_type: str,
    description: str | None = None,
    product_id: UUID | None = None,
    assigned_agent: str | None = None,
    cost_limit_usd: Decimal | None = None,
    max_turns: int = 10,
    timeout_seconds: int = 300,
    retry_limit: int = 2,
    priority: int = 50,
    depends_on_task_id: UUID | None = None,
) -> Task:
    now = datetime.now(timezone.utc)
    try:
        with business_scope(session, business_id) as scoped:
            if product_id is not None and scoped.get(Product, product_id) is None:
                raise ResourceNotFoundError("Product not found in this business.")
            if depends_on_task_id is not None and scoped.get(Task, depends_on_task_id) is None:
                raise ResourceNotFoundError("Dependency task not found in this business.")

            task = Task(
                business_id=business_id,
                product_id=product_id,
                title=title,
                description=description,
                task_type=task_type,
                status="queued",
                assigned_agent=assigned_agent,
                cost_limit_usd=(
                    _quantize_money(cost_limit_usd) if cost_limit_usd is not None else None
                ),
                max_turns=max_turns,
                timeout_seconds=timeout_seconds,
                retry_limit=retry_limit,
                retry_count=0,
                priority=priority,
                depends_on_task_id=depends_on_task_id,
                workflow_depth=0,
                created_at=now,
                updated_at=now,
            )
            scoped.add(task)
            session.flush()
            scoped.add(
                AuditLog(
                    business_id=business_id,
                    actor_type="owner",
                    actor_id=owner.user_id,
                    event_type="task.created",
                    target_type="task",
                    target_id=str(task.id),
                    details={
                        "title": task.title,
                        "task_type": task.task_type,
                        "product_id": str(product_id) if product_id else None,
                    },
                    created_at=now,
                )
            )
            session.commit()
    except ResourceNotFoundError:
        session.rollback()
        raise
    except Exception:
        session.rollback()
        raise
    return task


def list_tasks(
    session: Session, *, business_id: UUID, status: str | None = None
) -> list[Task]:
    with business_scope(session, business_id) as scoped:
        stmt = scoped.select(Task).order_by(Task.created_at.asc())
        if status is not None:
            stmt = stmt.where(Task.status == status)
        return list(session.execute(stmt).scalars().all())


def get_task(session: Session, *, business_id: UUID, task_id: UUID) -> Task:
    with business_scope(session, business_id) as scoped:
        task = scoped.get(Task, task_id)
        if task is None:
            raise ResourceNotFoundError("Task not found.")
        return task


def update_task(
    session: Session,
    *,
    business_id: UUID,
    owner: Owner,
    task_id: UUID,
    changes: dict,
) -> Task:
    now = datetime.now(timezone.utc)
    try:
        with business_scope(session, business_id) as scoped:
            task = scoped.get(Task, task_id)
            if task is None:
                raise ResourceNotFoundError("Task not found.")

            previous_status = task.status
            applied: dict[str, object] = {}
            for field in (
                "title",
                "description",
                "status",
                "assigned_agent",
                "cost_limit_usd",
                "max_turns",
                "timeout_seconds",
                "retry_limit",
                "priority",
            ):
                if field not in changes:
                    continue
                val = changes[field]
                if field == "cost_limit_usd" and val is not None:
                    val = _quantize_money(val)
                setattr(task, field, val)
                applied[field] = str(val) if isinstance(val, Decimal) else val

            task.updated_at = now
            event_type = (
                "task.cancelled"
                if previous_status != "cancelled" and task.status == "cancelled"
                else "task.updated"
            )
            scoped.add(
                AuditLog(
                    business_id=business_id,
                    actor_type="owner",
                    actor_id=owner.user_id,
                    event_type=event_type,
                    target_type="task",
                    target_id=str(task.id),
                    details={"previous_status": previous_status, "changes": applied},
                    created_at=now,
                )
            )
            session.commit()
    except ResourceNotFoundError:
        session.rollback()
        raise
    except Exception:
        session.rollback()
        raise
    return task
