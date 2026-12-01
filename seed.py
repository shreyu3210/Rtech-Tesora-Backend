"""
seed.py
───────
Standalone database seeding script for Rtech Tesora.

What it does (idempotent — safe to run multiple times)
──────────────────────────────────────────────────────
1. Ensures all ORM tables exist via `Base.metadata.create_all(bind=engine)`.
2. Creates a default Admin account if it does not already exist.
3. Populates default `pricing_rules` for all roles (`admin`, `super_agent`,
   `agent`, `end_user`) if missing.
4. Copies existing products from `../RtechTesora/data/tesora.db` (SQLite) into
   the MySQL `products` table without duplicating existing IDs.

Usage
─────
    cd backend
    venv/bin/python seed.py
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy.orm import Session

from app.database import Base, SessionLocal, engine
from app.models import PricingRule, Product, User, UserRole
from app.services.auth_service import hash_password

DEFAULT_ADMIN_EMAIL = os.getenv("SEED_ADMIN_EMAIL", "admin@rtechtesora.com")
DEFAULT_ADMIN_PASSWORD = os.getenv("SEED_ADMIN_PASSWORD", "Admin@1234")
DEFAULT_ADMIN_NAME = os.getenv("SEED_ADMIN_NAME", "Rtech Tesora Admin")

SQLITE_DB_PATH = (
    Path(__file__).resolve().parent.parent / "RtechTesora" / "data" / "tesora.db"
)

DEFAULT_PRICING_RULES: list[tuple[UserRole, float, float]] = [
    # (role, discount_percent, referral_bonus_discount)
    (UserRole.admin, 0.00, 0.00),
    (UserRole.super_agent, 20.00, 5.00),
    (UserRole.agent, 12.00, 3.00),
    (UserRole.end_user, 0.00, 0.00),
]


def _parse_sqlite_dt(value: str | None) -> datetime:
    if not value:
        return datetime.now(timezone.utc).replace(tzinfo=None)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    return datetime.now(timezone.utc).replace(tzinfo=None)


def seed_admin(db: Session) -> None:
    email = DEFAULT_ADMIN_EMAIL.lower().strip()
    existing = db.query(User).filter(User.email == email).first()
    if existing:
        print(f"[seed] Admin account already exists: {email}")
        return

    admin = User(
        email=email,
        hashed_password=hash_password(DEFAULT_ADMIN_PASSWORD),
        full_name=DEFAULT_ADMIN_NAME,
        role=UserRole.admin,
        is_active=True,
        is_2fa_enabled=False,
    )
    db.add(admin)
    db.commit()
    print(f"[seed] Created default Admin account: {email}")


def seed_pricing_rules(db: Session) -> None:
    existing_roles = {r.role for r in db.query(PricingRule).all()}
    added = 0
    for role, discount_pct, referral_bonus in DEFAULT_PRICING_RULES:
        if role in existing_roles:
            continue
        db.add(
            PricingRule(
                role=role,
                discount_percent=discount_pct,
                referral_bonus_discount=referral_bonus,
            )
        )
        added += 1

    if added:
        db.commit()
    print(
        f"[seed] Pricing rules: {added} created, "
        f"{len(DEFAULT_PRICING_RULES) - added} already existed."
    )


def seed_products_from_sqlite(db: Session) -> None:
    if not SQLITE_DB_PATH.exists():
        print(f"[seed] SQLite file not found at {SQLITE_DB_PATH} — skipping products.")
        return

    sqlite_conn = sqlite3.connect(str(SQLITE_DB_PATH))
    sqlite_conn.row_factory = sqlite3.Row
    try:
        rows = sqlite_conn.execute(
            """
            SELECT id, sku, title, category, handle, milor_url, image,
                   hover_image, description, price_inr, in_stock,
                   created_at, updated_at
            FROM products
            """
        ).fetchall()
    finally:
        sqlite_conn.close()

    if not rows:
        print("[seed] No products found in SQLite database.")
        return

    existing_ids = {row[0] for row in db.query(Product.id).all()}
    existing_handles = {row[0] for row in db.query(Product.handle).all()}

    to_insert: list[Product] = []
    skipped = 0
    for r in rows:
        pid = str(r["id"])
        handle = str(r["handle"])
        if pid in existing_ids or handle in existing_handles:
            skipped += 1
            continue

        existing_ids.add(pid)
        existing_handles.add(handle)
        to_insert.append(
            Product(
                id=pid,
                sku=r["sku"],
                title=str(r["title"]),
                category=str(r["category"]),
                handle=handle,
                milor_url=str(r["milor_url"]),
                image=str(r["image"]),
                hover_image=str(r["hover_image"]),
                description=str(r["description"] or ""),
                price_inr=int(r["price_inr"]) if r["price_inr"] is not None else None,
                in_stock=bool(r["in_stock"]),
                created_at=_parse_sqlite_dt(r["created_at"]),
                updated_at=_parse_sqlite_dt(r["updated_at"]),
            )
        )

    batch_size = 200
    for i in range(0, len(to_insert), batch_size):
        db.bulk_save_objects(to_insert[i : i + batch_size])
        db.commit()

    print(
        f"[seed] Products: {len(to_insert)} copied from SQLite, "
        f"{skipped} skipped (already present)."
    )


def main() -> None:
    print("[seed] Ensuring database tables exist...")
    Base.metadata.create_all(bind=engine)

    db = SessionLocal()
    try:
        seed_admin(db)
        seed_pricing_rules(db)
        seed_products_from_sqlite(db)
    finally:
        db.close()

    print("[seed] Done.")


if __name__ == "__main__":
    main()
