"""
app/routers/orders.py
─────────────────────
Referral validation, order inquiry submission, and Admin inquiry management.

Endpoints
─────────
GET   /referrals/validate               – Public. Validate a referral code & return discount %.
POST  /orders/inquiry                   – Public/Authenticated. Recalculates prices server-side,
                                          persists OrderInquiry + OrderInquiryItem snapshots,
                                          and dispatches HTML email via BackgroundTasks.
GET   /admin/inquiries                  – Admin only. List inquiries (filterable by status).
PATCH /admin/inquiries/{id}/status      – Admin only. Update inquiry status & internal notes.
"""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload

from app.database import get_db
from app.models import (
    OrderInquiry,
    OrderInquiryItem,
    OrderStatus,
    PricingRule,
    Product,
    User,
    UserRole,
)
from app.services.auth_service import get_current_user, get_optional_user, require_roles
from app.services.email_service import send_order_inquiry_email
from app.services.pricing_service import calculate_dynamic_price

router = APIRouter(tags=["Orders & Referrals"])

_PRIVILEGED_ROLES = {UserRole.admin, UserRole.super_agent, UserRole.agent}


# ─────────────────────────────────────────────────────────────────────────────
# Schemas
# ─────────────────────────────────────────────────────────────────────────────

class ReferralValidationOut(BaseModel):
    valid: bool
    code: str | None = None
    discount_percent: float = 0.0
    referrer_name: str | None = None
    referrer_role: str | None = None


class InquiryCartItemIn(BaseModel):
    product_id: str = Field(..., min_length=1, max_length=64)
    quantity: int = Field(default=1, ge=1, le=500)


class OrderInquiryCreateRequest(BaseModel):
    items: list[InquiryCartItemIn] = Field(..., min_length=1)
    customer_name: str = Field(..., min_length=1, max_length=200)
    customer_email: EmailStr
    customer_phone: str | None = Field(default=None, max_length=20)
    company_boutique: str | None = Field(default=None, max_length=200)

    shipping_address_line1: str | None = Field(default=None, max_length=300)
    shipping_address_line2: str | None = Field(default=None, max_length=300)
    shipping_city: str | None = Field(default=None, max_length=100)
    shipping_state: str | None = Field(default=None, max_length=100)
    shipping_pincode: str | None = Field(default=None, max_length=10)

    referral_code: str | None = Field(default=None, max_length=32)
    message: str | None = Field(default=None, max_length=4000)

    @field_validator("customer_name")
    @classmethod
    def _clean_name(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("customer_name is required.")
        return cleaned


class OrderInquiryItemOut(BaseModel):
    id: int
    product_id: str | None
    product_title: str
    product_sku: str | None
    product_category: str
    product_image: str
    quantity: int
    unit_price_inr: int

    model_config = {"from_attributes": True}


class OrderInquiryOut(BaseModel):
    id: int
    user_id: int | None
    customer_name: str
    customer_email: str
    customer_phone: str | None
    company_boutique: str | None
    shipping_address_line1: str | None
    shipping_address_line2: str | None
    shipping_city: str | None
    shipping_state: str | None
    shipping_pincode: str | None
    referral_code_used: str | None
    referred_by_user_id: int | None
    total_inr: int
    discount_applied_percent: float
    status: str
    internal_notes: str | None
    message: str | None
    created_at: datetime
    updated_at: datetime
    items: list[OrderInquiryItemOut] = []

    model_config = {"from_attributes": True}


class InquiryStatusUpdateRequest(BaseModel):
    status: OrderStatus
    internal_notes: str | None = Field(default=None, max_length=4000)


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _resolve_active_referrer(db: Session, code: str) -> User | None:
    normalized = code.strip().upper()
    if not normalized:
        return None
    return (
        db.query(User)
        .filter(
            func.upper(User.referral_code) == normalized,
            User.is_active.is_(True),
        )
        .first()
    )


def _get_referral_bonus_percent(db: Session, referrer: User) -> float:
    rule = db.query(PricingRule).filter(PricingRule.role == referrer.role).first()
    return float(rule.referral_bonus_discount) if rule else 0.0


def _get_role_discount_percent(db: Session, role: UserRole) -> float:
    rule = db.query(PricingRule).filter(PricingRule.role == role).first()
    return float(rule.discount_percent) if rule else 0.0


def _serialize_inquiry(inquiry: OrderInquiry) -> OrderInquiryOut:
    return OrderInquiryOut(
        id=inquiry.id,
        user_id=inquiry.user_id,
        customer_name=inquiry.customer_name,
        customer_email=inquiry.customer_email,
        customer_phone=inquiry.customer_phone,
        company_boutique=inquiry.company_boutique,
        shipping_address_line1=inquiry.shipping_address_line1,
        shipping_address_line2=inquiry.shipping_address_line2,
        shipping_city=inquiry.shipping_city,
        shipping_state=inquiry.shipping_state,
        shipping_pincode=inquiry.shipping_pincode,
        referral_code_used=inquiry.referral_code_used,
        referred_by_user_id=inquiry.referred_by_user_id,
        total_inr=inquiry.total_inr,
        discount_applied_percent=float(inquiry.discount_applied_percent),
        status=inquiry.status.value,
        internal_notes=inquiry.internal_notes,
        message=inquiry.message,
        created_at=inquiry.created_at,
        updated_at=inquiry.updated_at,
        items=[OrderInquiryItemOut.model_validate(it) for it in inquiry.items],
    )


# ─────────────────────────────────────────────────────────────────────────────
# GET /referrals/validate
# ─────────────────────────────────────────────────────────────────────────────

@router.get(
    "/referrals/validate",
    response_model=ReferralValidationOut,
    summary="Validate a referral code and return the applicable bonus discount %",
)
def validate_referral_code(
    code: str = Query(..., min_length=1, max_length=32),
    db: Session = Depends(get_db),
) -> ReferralValidationOut:
    referrer = _resolve_active_referrer(db, code)
    if not referrer:
        return ReferralValidationOut(valid=False)

    discount_pct = _get_referral_bonus_percent(db, referrer)
    return ReferralValidationOut(
        valid=True,
        code=referrer.referral_code,
        discount_percent=discount_pct,
        referrer_name=referrer.full_name,
        referrer_role=referrer.role.value,
    )


# ─────────────────────────────────────────────────────────────────────────────
# POST /orders/inquiry
# ─────────────────────────────────────────────────────────────────────────────

@router.post(
    "/orders/inquiry",
    response_model=OrderInquiryOut,
    status_code=status.HTTP_201_CREATED,
    summary="Submit an order inquiry (recalculates prices server-side & emails Org B)",
)
def create_order_inquiry(
    body: OrderInquiryCreateRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_optional_user),
) -> OrderInquiryOut:
    # 1. Merge duplicate product_ids in cart so unique constraint is respected
    merged_quantities: dict[str, int] = {}
    for item in body.items:
        merged_quantities[item.product_id] = (
            merged_quantities.get(item.product_id, 0) + item.quantity
        )

    product_ids = list(merged_quantities.keys())
    products = db.query(Product).filter(Product.id.in_(product_ids)).all()
    product_map = {p.id: p for p in products}

    missing_ids = [pid for pid in product_ids if pid not in product_map]
    if missing_ids:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Products not found: {', '.join(missing_ids)}",
        )

    # 2. Validate referral code if provided
    referring_user: User | None = None
    clean_referral_code = body.referral_code.strip() if body.referral_code else None
    if clean_referral_code:
        referring_user = _resolve_active_referrer(db, clean_referral_code)
        if not referring_user:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid or inactive referral code.",
            )
        clean_referral_code = referring_user.referral_code

    # 3. Determine effective discount %
    user_role = current_user.role if current_user else None
    if user_role in _PRIVILEGED_ROLES:
        discount_pct = _get_role_discount_percent(db, user_role)
    elif referring_user is not None:
        discount_pct = _get_referral_bonus_percent(db, referring_user)
    else:
        discount_pct = _get_role_discount_percent(db, UserRole.end_user)

    # 4. Recalculate prices server-side & prepare snapshot items
    total_inr = 0
    inquiry_items: list[OrderInquiryItem] = []
    email_items: list[dict] = []

    for pid, qty in merged_quantities.items():
        product = product_map[pid]
        dynamic_price = calculate_dynamic_price(
            product.price_inr,
            user_role,
            clean_referral_code,
            db,
        )
        unit_price = dynamic_price if dynamic_price is not None else 0
        total_inr += unit_price * qty

        inquiry_items.append(
            OrderInquiryItem(
                product_id=product.id,
                product_title=product.title,
                product_sku=product.sku,
                product_category=product.category,
                product_image=product.image,
                quantity=qty,
                unit_price_inr=unit_price,
            )
        )
        email_items.append(
            {
                "product_title": product.title,
                "product_sku": product.sku,
                "product_category": product.category,
                "quantity": qty,
                "unit_price_inr": unit_price,
            }
        )

    # 5. Persist OrderInquiry + items
    inquiry = OrderInquiry(
        user_id=current_user.id if current_user else None,
        customer_name=body.customer_name,
        customer_email=str(body.customer_email).lower().strip(),
        customer_phone=body.customer_phone.strip() if body.customer_phone else None,
        company_boutique=body.company_boutique.strip() if body.company_boutique else None,
        shipping_address_line1=body.shipping_address_line1.strip()
        if body.shipping_address_line1
        else None,
        shipping_address_line2=body.shipping_address_line2.strip()
        if body.shipping_address_line2
        else None,
        shipping_city=body.shipping_city.strip() if body.shipping_city else None,
        shipping_state=body.shipping_state.strip() if body.shipping_state else None,
        shipping_pincode=body.shipping_pincode.strip() if body.shipping_pincode else None,
        referral_code_used=clean_referral_code,
        referred_by_user_id=referring_user.id if referring_user else None,
        total_inr=total_inr,
        discount_applied_percent=discount_pct,
        status=OrderStatus.pending,
        message=body.message.strip() if body.message else None,
        items=inquiry_items,
    )
    db.add(inquiry)
    db.commit()
    db.refresh(inquiry)

    # 6. Collect CC recipients (referred Agent + parent Super Agent)
    cc_emails: list[str] = []
    referrer_label: str | None = None
    if referring_user is not None:
        cc_emails.append(referring_user.email)
        referrer_label = f"{referring_user.full_name} ({referring_user.role.value})"
        if referring_user.parent_id:
            parent_super_agent = (
                db.query(User)
                .filter(User.id == referring_user.parent_id, User.is_active.is_(True))
                .first()
            )
            if parent_super_agent:
                cc_emails.append(parent_super_agent.email)

    address_parts = [
        p
        for p in (
            inquiry.shipping_address_line1,
            inquiry.shipping_address_line2,
            inquiry.shipping_city,
            inquiry.shipping_state,
            inquiry.shipping_pincode,
        )
        if p
    ]
    shipping_address_str = ", ".join(address_parts)

    background_tasks.add_task(
        send_order_inquiry_email,
        inquiry_id=inquiry.id,
        customer_name=inquiry.customer_name,
        customer_email=inquiry.customer_email,
        customer_phone=inquiry.customer_phone,
        company_boutique=inquiry.company_boutique,
        shipping_address=shipping_address_str,
        message=inquiry.message,
        referral_code_used=inquiry.referral_code_used,
        referrer_label=referrer_label,
        discount_applied_percent=float(inquiry.discount_applied_percent),
        total_inr=inquiry.total_inr,
        items=email_items,
        cc_emails=cc_emails,
    )

    return _serialize_inquiry(inquiry)


# ─────────────────────────────────────────────────────────────────────────────
# GET /orders/my-inquiries  (Authenticated user's previous orders)
# ─────────────────────────────────────────────────────────────────────────────

@router.get(
    "/orders/my-inquiries",
    response_model=list[OrderInquiryOut],
    summary="List order inquiries placed by the authenticated user",
)
def get_my_inquiries(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[OrderInquiryOut]:
    inquiries = (
        db.query(OrderInquiry)
        .options(joinedload(OrderInquiry.items))
        .filter(OrderInquiry.user_id == current_user.id)
        .order_by(OrderInquiry.created_at.desc(), OrderInquiry.id.desc())
        .all()
    )
    return [_serialize_inquiry(inq) for inq in inquiries]


# ─────────────────────────────────────────────────────────────────────────────
# Admin Inquiry Management
# ─────────────────────────────────────────────────────────────────────────────

@router.get(
    "/admin/inquiries",
    response_model=list[OrderInquiryOut],
    summary="List all order inquiries (Admin only)",
)
def admin_list_inquiries(
    status_filter: OrderStatus | None = Query(default=None, alias="status"),
    db: Session = Depends(get_db),
    _: User = Depends(require_roles([UserRole.admin])),
) -> list[OrderInquiryOut]:
    query = db.query(OrderInquiry).options(joinedload(OrderInquiry.items))
    if status_filter is not None:
        query = query.filter(OrderInquiry.status == status_filter)

    inquiries = query.order_by(OrderInquiry.created_at.desc(), OrderInquiry.id.desc()).all()
    return [_serialize_inquiry(inq) for inq in inquiries]


@router.patch(
    "/admin/inquiries/{inquiry_id}/status",
    response_model=OrderInquiryOut,
    summary="Update an order inquiry's status and internal notes (Admin only)",
)
def admin_update_inquiry_status(
    inquiry_id: int,
    body: InquiryStatusUpdateRequest,
    db: Session = Depends(get_db),
    _: User = Depends(require_roles([UserRole.admin])),
) -> OrderInquiryOut:
    inquiry = (
        db.query(OrderInquiry)
        .options(joinedload(OrderInquiry.items))
        .filter(OrderInquiry.id == inquiry_id)
        .first()
    )
    if not inquiry:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Order inquiry not found.",
        )

    inquiry.status = body.status
    if body.internal_notes is not None:
        inquiry.internal_notes = body.internal_notes.strip() or None

    db.commit()
    db.refresh(inquiry)
    return _serialize_inquiry(inquiry)
