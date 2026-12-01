"""
app/services/pricing_service.py
───────────────────────────────
Centralized dynamic pricing calculation for Rtech Tesora.

Applies role-based discounts from `pricing_rules` for privileged roles
(admin, super_agent, agent) or referral bonus discounts for end_user / guest
callers who supply a valid agent/super_agent referral code.
"""

from __future__ import annotations

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import PricingRule, User, UserRole


_PRIVILEGED_ROLES = {UserRole.admin, UserRole.super_agent, UserRole.agent}


def _apply_discount(base_price: int, discount_percent: float) -> int:
    pct = max(0.0, min(100.0, float(discount_percent)))
    discounted = round(base_price * (1.0 - pct / 100.0))
    return max(0, int(discounted))


def calculate_dynamic_price(
    base_price: int | None,
    user_role: UserRole | str | None,
    referral_code: str | None,
    db: Session,
) -> int | None:
    """
    Calculate the effective INR price for a product given the caller's role
    and optional referral code.

    Rules:
    1. If `base_price` is None ("Price on Request"), return None.
    2. If `user_role` is `admin`, `super_agent`, or `agent`:
       apply `discount_percent` from `pricing_rules` for that role.
    3. Otherwise (`end_user` or anonymous guest):
       - If a valid active `referral_code` is provided, look up the referring
         user's `PricingRule` and apply its `referral_bonus_discount`.
       - Otherwise apply `discount_percent` for `UserRole.end_user` (typically 0%).
    """
    if base_price is None:
        return None

    resolved_role: UserRole | None = None
    if isinstance(user_role, UserRole):
        resolved_role = user_role
    elif isinstance(user_role, str) and user_role:
        try:
            resolved_role = UserRole(user_role)
        except ValueError:
            resolved_role = None

    if resolved_role in _PRIVILEGED_ROLES:
        rule = (
            db.query(PricingRule)
            .filter(PricingRule.role == resolved_role)
            .first()
        )
        discount = float(rule.discount_percent) if rule else 0.0
        return _apply_discount(base_price, discount)

    # End-user or guest: check referral_code first
    if referral_code and referral_code.strip():
        normalized_code = referral_code.strip().upper()
        referring_user = (
            db.query(User)
            .filter(
                func.upper(User.referral_code) == normalized_code,
                User.is_active.is_(True),
            )
            .first()
        )
        if referring_user is not None:
            ref_rule = (
                db.query(PricingRule)
                .filter(PricingRule.role == referring_user.role)
                .first()
            )
            bonus_discount = float(ref_rule.referral_bonus_discount) if ref_rule else 0.0
            return _apply_discount(base_price, bonus_discount)

    # Fallback to end_user base rule
    end_user_rule = (
        db.query(PricingRule)
        .filter(PricingRule.role == UserRole.end_user)
        .first()
    )
    end_user_discount = float(end_user_rule.discount_percent) if end_user_rule else 0.0
    return _apply_discount(base_price, end_user_discount)
