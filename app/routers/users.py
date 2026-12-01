"""
app/routers/users.py
────────────────────
3-tier hierarchy & user management endpoints:

    admin
      └── super_agent  (state-level, created via POST /admin/users)
            └── agent  (city/district-level, parent_id → super_agent.id)

Endpoints
─────────
POST /admin/users          – Admin only. Create a super_agent or agent with
                             an auto-generated unique referral_code.
GET  /admin/users          – Admin only. List users, filterable by role & state.
GET  /hierarchy/my-agents  – Super Agent only. List all agents under the caller
                             along with each agent's referral inquiry count.
"""

from __future__ import annotations

import re
import secrets
import string

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, EmailStr, field_validator
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import OrderInquiry, User, UserRole
from app.services.auth_service import (
    get_user_by_email,
    hash_password,
    require_roles,
)

router = APIRouter(tags=["Users & Hierarchy"])


# ─────────────────────────────────────────────────────────────────────────────
# Referral code generation helpers
# ─────────────────────────────────────────────────────────────────────────────

_STATE_CODES: dict[str, str] = {
    "andhra pradesh": "AP",
    "arunachal pradesh": "AR",
    "assam": "AS",
    "bihar": "BR",
    "chhattisgarh": "CG",
    "delhi": "DL",
    "new delhi": "DL",
    "goa": "GA",
    "gujarat": "GJ",
    "haryana": "HR",
    "himachal pradesh": "HP",
    "jammu and kashmir": "JK",
    "jharkhand": "JH",
    "karnataka": "KA",
    "kerala": "KL",
    "ladakh": "LA",
    "madhya pradesh": "MP",
    "maharashtra": "MH",
    "manipur": "MN",
    "meghalaya": "ML",
    "mizoram": "MZ",
    "nagaland": "NL",
    "odisha": "OD",
    "punjab": "PB",
    "rajasthan": "RJ",
    "sikkim": "SK",
    "tamil nadu": "TN",
    "telangana": "TS",
    "tripura": "TR",
    "uttar pradesh": "UP",
    "uttarakhand": "UK",
    "west bengal": "WB",
    "chandigarh": "CH",
    "puducherry": "PY",
}

_CODE_ALPHABET = string.ascii_uppercase + string.digits


def _derive_state_code(state: str) -> str:
    cleaned = re.sub(r"\s+", " ", state.strip().lower())
    if cleaned in _STATE_CODES:
        return _STATE_CODES[cleaned]
    letters = re.sub(r"[^A-Z0-9]", "", state.upper())
    return (letters[:2] or "IN").ljust(2, "X")


def _generate_unique_referral_code(db: Session, state: str) -> str:
    """
    Generate a unique referral code formatted as `RT-{STATE_CODE}-{RANDOM4}`.
    Retries if a collision occurs in the database.
    """
    state_code = _derive_state_code(state)
    for _ in range(25):
        rand4 = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(4))
        candidate = f"RT-{state_code}-{rand4}"
        exists = db.query(User.id).filter(User.referral_code == candidate).first()
        if not exists:
            return candidate
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Unable to generate a unique referral code. Please retry.",
    )


# ─────────────────────────────────────────────────────────────────────────────
# Schemas
# ─────────────────────────────────────────────────────────────────────────────

class AdminCreateUserRequest(BaseModel):
    full_name: str
    email: EmailStr
    password: str
    phone: str | None = None
    role: UserRole
    state: str | None = None
    city_district: str | None = None
    parent_id: int | None = None
    is_active: bool = True

    @field_validator("full_name")
    @classmethod
    def _validate_full_name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("full_name must not be blank.")
        if len(v) > 200:
            raise ValueError("full_name must be 200 characters or fewer.")
        return v

    @field_validator("password")
    @classmethod
    def _validate_password(cls, v: str) -> str:
        if len(v) < 8:
            raise ValueError("Password must be at least 8 characters.")
        return v


class AdminUpdateUserRequest(BaseModel):
    full_name: str | None = None
    phone: str | None = None
    role: UserRole | None = None
    state: str | None = None
    city_district: str | None = None
    parent_id: int | None = None
    is_active: bool | None = None
    password: str | None = None

    @field_validator("full_name")
    @classmethod
    def _validate_full_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if not v:
            raise ValueError("full_name must not be blank.")
        if len(v) > 200:
            raise ValueError("full_name must be 200 characters or fewer.")
        return v

    @field_validator("password")
    @classmethod
    def _validate_password(cls, v: str | None) -> str | None:
        if v is None or v == "":
            return None
        if len(v) < 8:
            raise ValueError("Password must be at least 8 characters.")
        return v


class HierarchyUserOut(BaseModel):
    id: int
    email: str
    full_name: str
    phone: str | None
    role: str
    parent_id: int | None
    state: str | None
    city_district: str | None
    referral_code: str | None
    is_2fa_enabled: bool
    is_active: bool

    model_config = {"from_attributes": True}


class AgentWithInquiryCountOut(HierarchyUserOut):
    referral_inquiry_count: int = 0


# ─────────────────────────────────────────────────────────────────────────────
# POST /admin/users  (Admin only)
# ─────────────────────────────────────────────────────────────────────────────

@router.post(
    "/admin/users",
    response_model=HierarchyUserOut,
    status_code=status.HTTP_201_CREATED,
    summary="Create a user (Admin only)",
)
def admin_create_user(
    body: AdminCreateUserRequest,
    db: Session = Depends(get_db),
    _: User = Depends(require_roles([UserRole.admin])),
) -> HierarchyUserOut:
    """
    Create a user account as Admin:

    - **super_agent**: requires `state` (must not set `parent_id`), generates `referral_code`.
    - **agent**: requires `city_district` and `parent_id` pointing to a valid
      `super_agent` (inherits `state` from parent if omitted), generates `referral_code`.
    - **end_user** / **admin**: standard account creation without referral_code.
    """
    email = body.email.lower().strip()
    if get_user_by_email(db, email):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists.",
        )

    resolved_state: str | None = body.state.strip() if body.state else None
    resolved_city: str | None = body.city_district.strip() if body.city_district else None
    resolved_parent_id: int | None = None
    referral_code: str | None = None

    if body.role == UserRole.super_agent:
        if not resolved_state:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="'state' is required when creating a super_agent.",
            )
        if body.parent_id is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="A super_agent cannot have a parent_id.",
            )
        referral_code = _generate_unique_referral_code(db, resolved_state)

    elif body.role == UserRole.agent:
        if not resolved_city:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="'city_district' is required when creating an agent.",
            )
        if body.parent_id is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="'parent_id' (a valid super_agent ID) is required when creating an agent.",
            )

        parent = db.query(User).filter(User.id == body.parent_id).first()
        if not parent or parent.role != UserRole.super_agent:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="parent_id must reference an existing user with role 'super_agent'.",
            )
        if not parent.is_active:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="The referenced super_agent account is inactive.",
            )

        resolved_parent_id = parent.id
        if not resolved_state:
            resolved_state = parent.state

        if not resolved_state:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Could not determine 'state' from payload or parent super_agent.",
            )
        referral_code = _generate_unique_referral_code(db, resolved_state)

    user = User(
        email=email,
        hashed_password=hash_password(body.password),
        full_name=body.full_name,
        phone=body.phone.strip() if body.phone else None,
        role=body.role,
        parent_id=resolved_parent_id,
        state=resolved_state,
        city_district=resolved_city,
        referral_code=referral_code,
        is_active=body.is_active,
        is_2fa_enabled=False,
    )
    db.add(user)
    try:
        db.commit()
        db.refresh(user)
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="User with this email or referral code already exists.",
        )

    return HierarchyUserOut.model_validate(user)


# ─────────────────────────────────────────────────────────────────────────────
# GET /admin/users  (Admin only)
# ─────────────────────────────────────────────────────────────────────────────

@router.get(
    "/admin/users",
    response_model=list[HierarchyUserOut],
    summary="List users, filterable by role and state (Admin only)",
)
def admin_list_users(
    role: UserRole | None = Query(default=None, description="Filter by user role"),
    state: str | None = Query(default=None, description="Filter by state (case-insensitive)"),
    db: Session = Depends(get_db),
    _: User = Depends(require_roles([UserRole.admin])),
) -> list[HierarchyUserOut]:
    query = db.query(User)

    if role is not None:
        query = query.filter(User.role == role)
    if state is not None and state.strip():
        query = query.filter(func.lower(User.state) == state.strip().lower())

    users = query.order_by(User.id.desc()).all()
    return [HierarchyUserOut.model_validate(u) for u in users]


# ─────────────────────────────────────────────────────────────────────────────
# PATCH /admin/users/{user_id}  (Admin only)
# ─────────────────────────────────────────────────────────────────────────────

@router.patch(
    "/admin/users/{user_id}",
    response_model=HierarchyUserOut,
    summary="Update a user's details, role, hierarchy, or password (Admin only)",
)
def admin_update_user(
    user_id: int,
    body: AdminUpdateUserRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserRole.admin])),
) -> HierarchyUserOut:
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found.",
        )

    payload = body.model_dump(exclude_unset=True)

    if user_id == current_user.id and payload.get("is_active") is False:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You cannot deactivate your own admin account.",
        )

    next_role = payload.get("role") or user.role
    next_state = (
        (payload["state"].strip() if payload["state"] else None)
        if "state" in payload
        else user.state
    )
    next_city = (
        (payload["city_district"].strip() if payload["city_district"] else None)
        if "city_district" in payload
        else user.city_district
    )
    next_parent_id = (
        payload["parent_id"] if "parent_id" in payload else user.parent_id
    )

    if next_role == UserRole.super_agent:
        if not next_state:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="'state' is required for a super_agent.",
            )
        next_parent_id = None
    elif next_role == UserRole.agent:
        if not next_city:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="'city_district' is required for an agent.",
            )
        if next_parent_id is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="'parent_id' (a valid super_agent ID) is required for an agent.",
            )
        if next_parent_id == user_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="A user cannot be their own parent.",
            )
        parent = db.query(User).filter(User.id == next_parent_id).first()
        if not parent or parent.role != UserRole.super_agent:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="parent_id must reference an existing user with role 'super_agent'.",
            )
        if not next_state:
            next_state = parent.state
    else:
        next_parent_id = None

    if "full_name" in payload and payload["full_name"] is not None:
        user.full_name = payload["full_name"]
    if "phone" in payload:
        user.phone = payload["phone"].strip() if payload["phone"] else None
    if "is_active" in payload and payload["is_active"] is not None:
        user.is_active = payload["is_active"]
    if "password" in payload and payload["password"]:
        user.hashed_password = hash_password(payload["password"])

    user.role = next_role
    user.state = next_state
    user.city_district = next_city
    user.parent_id = next_parent_id

    if next_role in (UserRole.super_agent, UserRole.agent) and not user.referral_code and next_state:
        user.referral_code = _generate_unique_referral_code(db, next_state)

    db.commit()
    db.refresh(user)
    return HierarchyUserOut.model_validate(user)


# ─────────────────────────────────────────────────────────────────────────────
# DELETE /admin/users/{user_id}  (Admin only)
# ─────────────────────────────────────────────────────────────────────────────

@router.delete(
    "/admin/users/{user_id}",
    summary="Delete or deactivate a user (Admin only)",
)
def admin_delete_user(
    user_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserRole.admin])),
):
    if user_id == current_user.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You cannot delete your own admin account.",
        )

    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found.",
        )

    has_sub_agents = (
        db.query(User.id).filter(User.parent_id == user_id).first() is not None
    )
    has_inquiries = (
        db.query(OrderInquiry.id)
        .filter(
            or_(
                OrderInquiry.user_id == user_id,
                OrderInquiry.referred_by_user_id == user_id,
            )
        )
        .first()
        is not None
    )

    if has_sub_agents or has_inquiries:
        user.is_active = False
        db.commit()
        return {
            "deleted": False,
            "deactivated": True,
            "message": "User has linked order inquiries or sub-agents and was deactivated instead of deleted.",
        }

    db.delete(user)
    db.commit()
    return {
        "deleted": True,
        "deactivated": False,
        "message": "User deleted.",
    }


# ─────────────────────────────────────────────────────────────────────────────
# GET /hierarchy/my-agents  (Super Agent only)
# ─────────────────────────────────────────────────────────────────────────────

@router.get(
    "/hierarchy/my-agents",
    response_model=list[AgentWithInquiryCountOut],
    summary="List all agents under the authenticated Super Agent with referral inquiry counts",
)
def get_my_agents(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles([UserRole.super_agent])),
) -> list[AgentWithInquiryCountOut]:
    rows = (
        db.query(
            User,
            func.count(OrderInquiry.id).label("referral_inquiry_count"),
        )
        .outerjoin(
            OrderInquiry,
            OrderInquiry.referred_by_user_id == User.id,
        )
        .filter(
            User.parent_id == current_user.id,
            User.role == UserRole.agent,
        )
        .group_by(User.id)
        .order_by(User.id.desc())
        .all()
    )

    result: list[AgentWithInquiryCountOut] = []
    for agent, inquiry_count in rows:
        item = HierarchyUserOut.model_validate(agent).model_dump()
        item["referral_inquiry_count"] = int(inquiry_count or 0)
        result.append(AgentWithInquiryCountOut(**item))
    return result
