"""
app/models.py
─────────────
SQLAlchemy ORM models for the Rtech Tesora backend.

Tables
──────
1. products          – mirrors the existing RtechTesora Next.js MySQL schema
2. users             – multi-role user tree (admin → super_agent → agent → end_user)
3. pricing_rules     – per-role discount and referral bonus configuration
4. order_inquiries   – customer order/enquiry header
5. order_inquiry_items – line-items (product snapshot) attached to an enquiry

Conventions
───────────
• All PKs are VARCHAR(64) or BIGINT UNSIGNED AUTO_INCREMENT to match the
  existing Node.js data (string timestamp IDs for products).
• Soft-enum columns (role, order status) use SQLAlchemy's Enum type so MySQL
  stores them as tiny ENUM columns with CHECK-equivalent enforcement.
• Timestamps are DATETIME defaulting to UTC now; updated_at uses onupdate.
• All FKs have proper ON DELETE behaviour to keep referential integrity.
"""

import enum
from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship, synonym

from app.database import Base


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)  # naïve UTC for MySQL


# ─────────────────────────────────────────────────────────────────────────────
# 1. Products  (mirrors the Next.js / existing MySQL schema exactly)
# ─────────────────────────────────────────────────────────────────────────────

class Product(Base):
    """
    Mirrors the existing `products` table created by the Next.js app so that
    both the Node API and this FastAPI backend share the same rows.

    Columns are intentionally named in snake_case to match what the Node.js
    db.ts layer writes (milor_url, hover_image, price_inr, in_stock …).
    """

    __tablename__ = "products"

    id: Mapped[str] = mapped_column(
        String(64), primary_key=True, comment="Timestamp-based ID from Next.js layer"
    )
    sku: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="Format: RT-{CAT}-{last4}"
    )
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    category: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        comment="Rings | Necklaces | Bracelets | Earrings | Pendants | Charms",
    )
    handle: Mapped[str] = mapped_column(
        String(255), nullable=False, unique=True, comment="URL-safe slug"
    )
    milor_url: Mapped[str] = mapped_column(Text, nullable=False)
    image: Mapped[str] = mapped_column(Text, nullable=False)
    hover_image: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    price_inr: Mapped[int | None] = mapped_column(Integer, nullable=True)
    in_stock: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    sort_order: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        comment="Maintained by Next.js; NULL for FastAPI-created rows",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow, onupdate=_utcnow
    )

    # Relationships (back-references from order items)
    order_items: Mapped[list["OrderInquiryItem"]] = relationship(
        "OrderInquiryItem", back_populates="product"
    )

    __table_args__ = (
        Index("idx_products_category", "category"),
        Index("idx_products_in_stock", "in_stock"),
    )


# ─────────────────────────────────────────────────────────────────────────────
# 2. Users  (multi-role, self-referencing tree)
# ─────────────────────────────────────────────────────────────────────────────

class UserRole(str, enum.Enum):
    """Hierarchy: admin > super_agent > agent > end_user"""

    admin = "admin"
    super_agent = "super_agent"
    agent = "agent"
    end_user = "end_user"


class User(Base):
    """
    Multi-role user table supporting a 3-level agent hierarchy:

        admin
          └── super_agent  (one per state; linked agents sit below them)
                └── agent  (city/district level, parent_id → super_agent.id)
                      └── end_user  (retail customer; may have no parent)

    Referral flow
    ─────────────
    Every agent and end_user has a unique referral_code.  When a customer
    places an order enquiry they supply a referral_code; the backend resolves
    that to referred_by_user_id on the OrderInquiry row and applies the
    PricingRule discount for the referring agent's role.
    """

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(BigInteger, "mysql"),
        primary_key=True,
        autoincrement=True,
    )
    email: Mapped[str] = mapped_column(String(254), nullable=False, unique=True)
    hashed_password: Mapped[str] = mapped_column(String(128), nullable=False)
    password_hash = synonym("hashed_password")
    full_name: Mapped[str] = mapped_column(String(200), nullable=False)
    phone: Mapped[str | None] = mapped_column(String(20), nullable=True)

    role: Mapped[UserRole] = mapped_column(
        Enum(UserRole, name="user_role_enum"),
        nullable=False,
        default=UserRole.end_user,
    )

    # ── Agent hierarchy ───────────────────────────────────────────────────
    # An agent's parent is their state super_agent (or NULL for top-level roles)
    parent_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="Links agent → super_agent; NULL for admin and super_agent",
    )

    # ── Geography ─────────────────────────────────────────────────────────
    # Required for super_agents (state) and agents (city/district)
    state: Mapped[str | None] = mapped_column(
        String(100), nullable=True, comment="Indian state name, e.g. Maharashtra"
    )
    city_district: Mapped[str | None] = mapped_column(
        String(100), nullable=True, comment="City or district, e.g. Mumbai"
    )

    # ── Referral ──────────────────────────────────────────────────────────
    referral_code: Mapped[str | None] = mapped_column(
        String(32),
        nullable=True,
        unique=True,
        comment="Unique code agents share with customers; NULL for end_users who haven't been assigned one",
    )

    # ── 2FA (TOTP via PyOTP) ──────────────────────────────────────────────
    totp_secret: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="Base32-encoded TOTP secret (pyotp)"
    )
    is_2fa_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )

    # ── Account state ─────────────────────────────────────────────────────
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow, onupdate=_utcnow
    )

    # ── Self-referencing relationships ────────────────────────────────────
    parent: Mapped["User | None"] = relationship(
        "User",
        remote_side="User.id",
        back_populates="children",
        foreign_keys=[parent_id],
    )
    children: Mapped[list["User"]] = relationship(
        "User",
        back_populates="parent",
        foreign_keys=[parent_id],
    )

    # ── Order enquiries this user placed (as customer) ────────────────────
    order_inquiries: Mapped[list["OrderInquiry"]] = relationship(
        "OrderInquiry",
        foreign_keys="OrderInquiry.user_id",
        back_populates="user",
    )
    # ── Enquiries where this user's referral code was used ────────────────
    referred_inquiries: Mapped[list["OrderInquiry"]] = relationship(
        "OrderInquiry",
        foreign_keys="OrderInquiry.referred_by_user_id",
        back_populates="referring_user",
    )

    __table_args__ = (
        Index("idx_users_role", "role"),
        Index("idx_users_state", "state"),
    )


# ─────────────────────────────────────────────────────────────────────────────
# 3. Pricing Rules  (role-based discount matrix)
# ─────────────────────────────────────────────────────────────────────────────

class PricingRule(Base):
    """
    One row per UserRole defines:

    discount_percent
        Applied to the product's price_inr for orders placed by (or through)
        this role.  E.g. agent = 12.00 → 12 % off retail.

    referral_bonus_discount
        Additional discount granted when a customer uses an agent's referral
        code.  E.g. 2.50 → customer gets an extra 2.5 % off because they
        were referred by an agent.

    Both columns are NUMERIC(5, 2) so values like 12.75 round-trip cleanly.
    """

    __tablename__ = "pricing_rules"

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=True)
    role: Mapped[UserRole] = mapped_column(
        Enum(UserRole, name="user_role_enum"),
        nullable=False,
        unique=True,
        comment="One rule per role",
    )
    discount_percent: Mapped[float] = mapped_column(
        Numeric(5, 2),
        nullable=False,
        default=0.00,
        comment="Percentage discount off price_inr for this role",
    )
    referral_bonus_discount: Mapped[float] = mapped_column(
        Numeric(5, 2),
        nullable=False,
        default=0.00,
        comment="Extra % discount the referred customer receives",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow, onupdate=_utcnow
    )


# ─────────────────────────────────────────────────────────────────────────────
# 4. Order Inquiries  (enquiry header)
# ─────────────────────────────────────────────────────────────────────────────

class OrderStatus(str, enum.Enum):
    pending = "pending"
    confirmed = "confirmed"
    processing = "processing"
    shipped = "shipped"
    delivered = "delivered"
    cancelled = "cancelled"


class OrderInquiry(Base):
    """
    Captures a customer's wholesale/retail enquiry.

    Pricing logic (applied by the service layer before persisting)
    ──────────────────────────────────────────────────────────────
    1. Look up the PricingRule for the user's role (or end_user if anonymous).
    2. If referral_code_used is set, additionally apply referral_bonus_discount
       from the referring agent's PricingRule.
    3. Store the final total_inr so the row is self-contained.
    """

    __tablename__ = "order_inquiries"

    id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=True
    )

    # ── Customer identity ─────────────────────────────────────────────────
    user_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="Logged-in user; NULL for guest enquiries",
    )
    # Always capture contact info explicitly (guest-safe)
    customer_name: Mapped[str] = mapped_column(String(200), nullable=False)
    customer_email: Mapped[str] = mapped_column(String(254), nullable=False)
    customer_phone: Mapped[str | None] = mapped_column(String(20), nullable=True)
    company_boutique: Mapped[str | None] = mapped_column(String(200), nullable=True)

    # ── Shipping / Delivery address ───────────────────────────────────────
    shipping_address_line1: Mapped[str | None] = mapped_column(
        String(300), nullable=True
    )
    shipping_address_line2: Mapped[str | None] = mapped_column(
        String(300), nullable=True
    )
    shipping_city: Mapped[str | None] = mapped_column(String(100), nullable=True)
    shipping_state: Mapped[str | None] = mapped_column(String(100), nullable=True)
    shipping_pincode: Mapped[str | None] = mapped_column(String(10), nullable=True)

    # ── Referral ──────────────────────────────────────────────────────────
    referral_code_used: Mapped[str | None] = mapped_column(
        String(32),
        nullable=True,
        comment="Referral code entered by customer at checkout",
    )
    referred_by_user_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="Resolved user.id of the agent whose code was used",
    )

    # ── Financials ────────────────────────────────────────────────────────
    total_inr: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        comment="Final order total in INR paise or rupees (whole number)",
    )
    discount_applied_percent: Mapped[float] = mapped_column(
        Numeric(5, 2),
        nullable=False,
        default=0.00,
        comment="Total discount percentage applied to this order",
    )

    # ── Status & Notes ────────────────────────────────────────────────────
    status: Mapped[OrderStatus] = mapped_column(
        Enum(OrderStatus, name="order_status_enum"),
        nullable=False,
        default=OrderStatus.pending,
    )
    internal_notes: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="Admin-only notes"
    )
    message: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="Customer's enquiry message"
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow, onupdate=_utcnow
    )

    # ── Relationships ─────────────────────────────────────────────────────
    user: Mapped["User | None"] = relationship(
        "User",
        foreign_keys=[user_id],
        back_populates="order_inquiries",
    )
    referring_user: Mapped["User | None"] = relationship(
        "User",
        foreign_keys=[referred_by_user_id],
        back_populates="referred_inquiries",
    )
    items: Mapped[list["OrderInquiryItem"]] = relationship(
        "OrderInquiryItem",
        back_populates="order_inquiry",
        cascade="all, delete-orphan",
    )

    __table_args__ = (
        Index("idx_order_inquiries_status", "status"),
        Index("idx_order_inquiries_created_at", "created_at"),
    )


# ─────────────────────────────────────────────────────────────────────────────
# 5. Order Inquiry Items  (product snapshot line-items)
# ─────────────────────────────────────────────────────────────────────────────

class OrderInquiryItem(Base):
    """
    One row per product per enquiry.

    Snapshot columns (title, sku, image) are copied from the product at the
    time the enquiry is created so the line-item remains accurate even if the
    product is later edited or deleted.
    """

    __tablename__ = "order_inquiry_items"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)

    order_inquiry_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("order_inquiries.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    # ── Product reference (nullable so row survives product deletion) ─────
    product_id: Mapped[str | None] = mapped_column(
        String(64),
        ForeignKey("products.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    # ── Snapshot of product at time of enquiry ────────────────────────────
    product_title: Mapped[str] = mapped_column(
        String(500), nullable=False, comment="Copied from product.title"
    )
    product_sku: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="Copied from product.sku"
    )
    product_category: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="Copied from product.category"
    )
    product_image: Mapped[str] = mapped_column(
        Text, nullable=False, comment="Copied from product.image"
    )

    # ── Quantity & Pricing ────────────────────────────────────────────────
    quantity: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=1
    )
    unit_price_inr: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        comment="price_inr at time of enquiry (0 = Price on Request)",
    )

    # ── Relationships ─────────────────────────────────────────────────────
    order_inquiry: Mapped["OrderInquiry"] = relationship(
        "OrderInquiry", back_populates="items"
    )
    product: Mapped["Product | None"] = relationship(
        "Product", back_populates="order_items"
    )

    __table_args__ = (
        UniqueConstraint(
            "order_inquiry_id",
            "product_id",
            name="uq_order_item_inquiry_product",
        ),
    )
