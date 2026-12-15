"""Business-scoped Product endpoints."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy.orm import Session

from app.api.deps import get_db
from app.auth.permissions import BusinessContext, require_business_access, require_not_archived
from app.services import operations as ops
from app.services.operations import ResourceNotFoundError

router = APIRouter(prefix="/businesses/{business_id}/products", tags=["products"])

ProductStatus = Literal["idea", "draft", "active", "paused", "retired"]
ProductName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=2, max_length=160)
]
CurrencyCode = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=3, max_length=3, pattern=r"^[A-Za-z]{3}$")
]
MoneyAmount = Annotated[
    Decimal, Field(ge=Decimal("0.00"), max_digits=14, decimal_places=2)
]


class ProductCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: ProductName
    description: str | None = Field(default=None, max_length=2000)
    status: ProductStatus = "idea"
    unit_price: MoneyAmount | None = None
    currency: CurrencyCode = "GBP"


class ProductUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: ProductName | None = None
    description: str | None = Field(default=None, max_length=2000)
    status: ProductStatus | None = None
    unit_price: MoneyAmount | None = None
    currency: CurrencyCode | None = None


class ProductResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    business_id: UUID
    name: str
    description: str | None
    status: str
    unit_price: Decimal | None
    currency: str
    created_at: datetime
    updated_at: datetime


@router.post("", response_model=ProductResponse, status_code=status.HTTP_201_CREATED)
def create_product(
    body: ProductCreate,
    ctx: BusinessContext = Depends(require_not_archived),
    db: Session = Depends(get_db),
) -> ProductResponse:
    prod = ops.create_product(
        db,
        business_id=ctx.business_id,
        owner=ctx.owner,
        name=body.name,
        description=body.description,
        status=body.status,
        unit_price=body.unit_price,
        currency=body.currency,
    )
    return ProductResponse.model_validate(prod)


@router.get("", response_model=list[ProductResponse])
def list_products(
    status_filter: ProductStatus | None = Query(default=None, alias="status"),
    ctx: BusinessContext = Depends(require_business_access),
    db: Session = Depends(get_db),
) -> list[ProductResponse]:
    rows = ops.list_products(db, business_id=ctx.business_id, status=status_filter)
    return [ProductResponse.model_validate(r) for r in rows]


@router.get("/{product_id}", response_model=ProductResponse)
def get_product(
    product_id: UUID,
    ctx: BusinessContext = Depends(require_business_access),
    db: Session = Depends(get_db),
) -> ProductResponse:
    try:
        prod = ops.get_product(db, business_id=ctx.business_id, product_id=product_id)
    except ResourceNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Product not found."
        ) from None
    return ProductResponse.model_validate(prod)


@router.patch("/{product_id}", response_model=ProductResponse)
def update_product(
    product_id: UUID,
    body: ProductUpdate,
    ctx: BusinessContext = Depends(require_not_archived),
    db: Session = Depends(get_db),
) -> ProductResponse:
    changes = body.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="At least one field must be provided to update.",
        )
    try:
        prod = ops.update_product(
            db,
            business_id=ctx.business_id,
            owner=ctx.owner,
            product_id=product_id,
            changes=changes,
        )
    except ResourceNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Product not found."
        ) from None
    return ProductResponse.model_validate(prod)
