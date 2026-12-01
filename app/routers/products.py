"""
app/routers/products.py
───────────────────────
Product catalog (mirroring the Next.js DbProduct API contract) and live
pricing-rule management for Admins.

Public / Guest-aware Endpoints
──────────────────────────────
GET  /products                  – Paginated, filterable, searchable catalog with
                                  dynamic role/referral pricing.
GET  /products/{id}             – Single product with dynamic role/referral pricing.

Admin-only Endpoints
────────────────────
POST   /products                – Create a new product.
PATCH  /products/{id}           – Partial update of an existing product.
DELETE /products/{id}           – Delete a product.
GET    /admin/pricing-rules     – List all role-based pricing rules.
PATCH  /admin/pricing-rules/{role} – Update discount_percent / referral_bonus_discount.
"""

from __future__ import annotations

import re
import time

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import PricingRule, Product, User, UserRole
from app.services.auth_service import get_optional_user, require_roles
from app.services.pricing_service import calculate_dynamic_price

router = APIRouter(tags=["Products & Pricing"])

ALLOWED_CATEGORIES = {
    "Rings",
    "Necklaces",
    "Bracelets",
    "Earrings",
    "Pendants",
    "Charms",
}
DEFAULT_MILOR_URL = "https://www.milor.com/en-int"
_PRODUCT_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


# ─────────────────────────────────────────────────────────────────────────────
# Helpers & Serializers
# ─────────────────────────────────────────────────────────────────────────────

def _validate_product_id(product_id: str) -> None:
    if not _PRODUCT_ID_RE.match(product_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid product ID",
        )


def _validate_http_url(url: str, field_name: str) -> str:
    trimmed = url.strip()
    if not trimmed or len(trimmed) > 1024:
        raise ValueError(f"{field_name} must be a valid http(s) URL")
    if not (trimmed.startswith("https://") or trimmed.startswith("http://")):
        raise ValueError(f"{field_name} must be a valid http(s) URL")
    return trimmed


def _serialize_product(
    product: Product,
    *,
    user_role: UserRole | None,
    referral_code: str | None,
    db: Session,
) -> dict:
    dynamic_price = calculate_dynamic_price(
        product.price_inr,
        user_role,
        referral_code,
        db,
    )
    return {
        "id": product.id,
        "sku": product.sku,
        "title": product.title,
        "category": product.category,
        "handle": product.handle,
        "milorUrl": product.milor_url,
        "image": product.image,
        "hoverImage": product.hover_image,
        "description": product.description,
        "priceInr": dynamic_price,
        "inStock": bool(product.in_stock),
        "updatedAt": product.updated_at.isoformat() if product.updated_at else "",
    }


# ─────────────────────────────────────────────────────────────────────────────
# Schemas
# ─────────────────────────────────────────────────────────────────────────────

class ProductCreateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=300)
    category: str
    image: str
    hoverImage: str | None = None
    milorUrl: str | None = None
    description: str = Field(default="", max_length=4000)
    sku: str | None = Field(default=None, max_length=64)
    priceInr: int | None = Field(default=None, ge=0, le=100_000_000)
    inStock: bool = True

    @field_validator("title")
    @classmethod
    def _clean_title(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("title is required")
        return cleaned

    @field_validator("category")
    @classmethod
    def _clean_category(cls, v: str) -> str:
        cleaned = v.strip()
        if cleaned not in ALLOWED_CATEGORIES:
            raise ValueError("category is invalid")
        return cleaned

    @field_validator("image")
    @classmethod
    def _clean_image(cls, v: str) -> str:
        return _validate_http_url(v, "image")

    @field_validator("hoverImage")
    @classmethod
    def _clean_hover(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        return _validate_http_url(v, "hoverImage")

    @field_validator("milorUrl")
    @classmethod
    def _clean_milor(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        return _validate_http_url(v, "milorUrl")


class ProductUpdateRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=300)
    category: str | None = None
    image: str | None = None
    hoverImage: str | None = None
    milorUrl: str | None = None
    description: str | None = Field(default=None, max_length=4000)
    sku: str | None = Field(default=None, max_length=64)
    priceInr: int | None = Field(default=None, ge=0, le=100_000_000)
    inStock: bool | None = None

    @field_validator("title")
    @classmethod
    def _clean_title(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("title must be 1 to 300 characters")
        return cleaned

    @field_validator("category")
    @classmethod
    def _clean_category(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if cleaned not in ALLOWED_CATEGORIES:
            raise ValueError("category is invalid")
        return cleaned

    @field_validator("image")
    @classmethod
    def _clean_image(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return _validate_http_url(v, "image")

    @field_validator("hoverImage")
    @classmethod
    def _clean_hover(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return _validate_http_url(v, "hoverImage")

    @field_validator("milorUrl")
    @classmethod
    def _clean_milor(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return _validate_http_url(v, "milorUrl")


class PricingRuleOut(BaseModel):
    id: int
    role: str
    discount_percent: float
    referral_bonus_discount: float

    model_config = {"from_attributes": True}


class PricingRuleUpdateRequest(BaseModel):
    discount_percent: float | None = Field(default=None, ge=0.0, le=100.0)
    referral_bonus_discount: float | None = Field(default=None, ge=0.0, le=100.0)


# ─────────────────────────────────────────────────────────────────────────────
# Public Product Endpoints
# ─────────────────────────────────────────────────────────────────────────────

@router.get(
    "/products",
    summary="List products with category/search/pagination and dynamic pricing",
)
def list_products(
    category: str = Query(default="All"),
    search: str = Query(default=""),
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=24, ge=1, le=100),
    referral_code: str | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_optional_user),
):
    clean_category = category.strip() or "All"
    clean_search = search.strip()
    offset = (page - 1) * limit

    query = db.query(Product)
    if clean_category != "All":
        query = query.filter(Product.category == clean_category)

    if clean_search:
        pattern = f"%{clean_search.lower()}%"
        query = query.filter(
            or_(
                func.lower(Product.title).like(pattern),
                func.lower(Product.description).like(pattern),
                func.lower(func.coalesce(Product.sku, "")).like(pattern),
            )
        )

    total = query.count()
    rows = (
        query.order_by(
            Product.sort_order.asc(),
            Product.created_at.asc(),
            Product.id.asc(),
        )
        .offset(offset)
        .limit(limit)
        .all()
    )

    # Category counts across the entire catalog (matches Next.js API)
    cat_rows = (
        db.query(Product.category, func.count(Product.id))
        .group_by(Product.category)
        .all()
    )
    counts: dict[str, int] = {"All": 0}
    for cat_name, cnt in cat_rows:
        cnt_int = int(cnt)
        counts[str(cat_name)] = cnt_int
        counts["All"] += cnt_int

    user_role = current_user.role if current_user else None
    serialized = [
        _serialize_product(
            p,
            user_role=user_role,
            referral_code=referral_code,
            db=db,
        )
        for p in rows
    ]

    return {
        "products": serialized,
        "total": total,
        "counts": counts,
        "page": page,
        "limit": limit,
        "hasMore": offset + len(rows) < total,
    }


@router.get(
    "/products/{product_id}",
    summary="Fetch a single product by ID with dynamic pricing",
)
def get_product(
    product_id: str,
    referral_code: str | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_optional_user),
):
    _validate_product_id(product_id)
    product = db.query(Product).filter(Product.id == product_id).first()
    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Product not found",
        )

    user_role = current_user.role if current_user else None
    return {
        "product": _serialize_product(
            product,
            user_role=user_role,
            referral_code=referral_code,
            db=db,
        )
    }


# ─────────────────────────────────────────────────────────────────────────────
# Admin Product CRUD Endpoints
# ─────────────────────────────────────────────────────────────────────────────

@router.post(
    "/products",
    status_code=status.HTTP_201_CREATED,
    summary="Create a new product (Admin only)",
)
def create_product(
    body: ProductCreateRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserRole.admin])),
):
    pid = str(int(time.time() * 1000))
    slug = re.sub(r"[^a-z0-9]+", "-", body.title.lower()).strip("-")
    handle = f"{slug}-{pid[-4:]}" if slug else f"product-{pid[-4:]}"
    sku = (
        body.sku.strip()
        if body.sku and body.sku.strip()
        else f"RT-{body.category[:3].upper()}-{pid[-4:]}"
    )

    product = Product(
        id=pid,
        sku=sku,
        title=body.title,
        category=body.category,
        handle=handle,
        milor_url=body.milorUrl or DEFAULT_MILOR_URL,
        image=body.image,
        hover_image=body.hoverImage or body.image,
        description=body.description.strip(),
        price_inr=body.priceInr,
        in_stock=body.inStock,
    )
    db.add(product)
    try:
        db.commit()
        db.refresh(product)
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Product with this ID or handle already exists",
        )

    return {
        "product": _serialize_product(
            product,
            user_role=current_user.role,
            referral_code=None,
            db=db,
        )
    }


@router.patch(
    "/products/{product_id}",
    summary="Update a product (Admin only)",
)
def update_product(
    product_id: str,
    body: ProductUpdateRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserRole.admin])),
):
    _validate_product_id(product_id)
    product = db.query(Product).filter(Product.id == product_id).first()
    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Product not found",
        )

    payload = body.model_dump(exclude_unset=True)
    if "title" in payload and payload["title"] is not None:
        product.title = payload["title"]
    if "category" in payload and payload["category"] is not None:
        product.category = payload["category"]
    if "description" in payload and payload["description"] is not None:
        product.description = payload["description"].strip()
    if "image" in payload and payload["image"] is not None:
        product.image = payload["image"]
    if "hoverImage" in payload and payload["hoverImage"] is not None:
        product.hover_image = payload["hoverImage"]
    if "milorUrl" in payload and payload["milorUrl"] is not None:
        product.milor_url = payload["milorUrl"]
    if "sku" in payload:
        product.sku = payload["sku"].strip() if payload["sku"] else None
    if "priceInr" in payload:
        product.price_inr = payload["priceInr"]
    if "inStock" in payload and payload["inStock"] is not None:
        product.in_stock = payload["inStock"]

    db.commit()
    db.refresh(product)

    return {
        "product": _serialize_product(
            product,
            user_role=current_user.role,
            referral_code=None,
            db=db,
        )
    }


@router.delete(
    "/products/{product_id}",
    summary="Delete a product (Admin only)",
)
def delete_product(
    product_id: str,
    db: Session = Depends(get_db),
    _: User = Depends(require_roles([UserRole.admin])),
):
    _validate_product_id(product_id)
    product = db.query(Product).filter(Product.id == product_id).first()
    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Product not found",
        )

    db.delete(product)
    db.commit()
    return {"deleted": True}


# ─────────────────────────────────────────────────────────────────────────────
# Admin Pricing Rules Endpoints
# ─────────────────────────────────────────────────────────────────────────────

@router.get(
    "/admin/pricing-rules",
    response_model=list[PricingRuleOut],
    summary="List all role-based pricing rules (Admin only)",
)
def get_pricing_rules(
    db: Session = Depends(get_db),
    _: User = Depends(require_roles([UserRole.admin])),
) -> list[PricingRuleOut]:
    rules = db.query(PricingRule).order_by(PricingRule.id.asc()).all()
    return [
        PricingRuleOut(
            id=r.id,
            role=r.role.value,
            discount_percent=float(r.discount_percent),
            referral_bonus_discount=float(r.referral_bonus_discount),
        )
        for r in rules
    ]


@router.patch(
    "/admin/pricing-rules/{role}",
    response_model=PricingRuleOut,
    summary="Update discount percentages for a role live (Admin only)",
)
def update_pricing_rule(
    role: UserRole,
    body: PricingRuleUpdateRequest,
    db: Session = Depends(get_db),
    _: User = Depends(require_roles([UserRole.admin])),
) -> PricingRuleOut:
    rule = db.query(PricingRule).filter(PricingRule.role == role).first()
    if not rule:
        rule = PricingRule(
            role=role,
            discount_percent=body.discount_percent or 0.0,
            referral_bonus_discount=body.referral_bonus_discount or 0.0,
        )
        db.add(rule)
    else:
        if body.discount_percent is not None:
            rule.discount_percent = body.discount_percent
        if body.referral_bonus_discount is not None:
            rule.referral_bonus_discount = body.referral_bonus_discount

    db.commit()
    db.refresh(rule)
    return PricingRuleOut(
        id=rule.id,
        role=rule.role.value,
        discount_percent=float(rule.discount_percent),
        referral_bonus_discount=float(rule.referral_bonus_discount),
    )
