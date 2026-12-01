"""
app/services/auth_service.py
────────────────────────────
All authentication primitives consumed by the auth router and any other router
that needs identity / RBAC checks.

Responsibilities
────────────────
1. Password hashing / verification  (passlib[bcrypt])
2. JWT minting and verification     (python-jose)
   • Full access tokens  (normal login, 2FA already done)
   • Short-lived temp tokens  (5-minute 2FA challenge tokens)
3. TOTP secret generation + code verification  (pyotp)
4. FastAPI dependencies
   • get_current_user        – raises 401 if token is missing or invalid
   • get_optional_user       – returns None for unauthenticated callers
   • require_roles([...])    – returns a dependency that raises 403 for wrong role
"""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

import pyotp
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import ExpiredSignatureError, JWTError, jwt
from passlib.context import CryptContext
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models import User, UserRole


# ─────────────────────────────────────────────────────────────────────────────
# Constants
# ─────────────────────────────────────────────────────────────────────────────

TEMP_TOKEN_EXPIRE_MINUTES: int = 5   # used during the 2FA challenge
TEMP_TOKEN_AUDIENCE: str = "rtech:2fa-challenge"
ACCESS_TOKEN_AUDIENCE: str = "rtech:access"


# ─────────────────────────────────────────────────────────────────────────────
# 1. Password hashing
# ─────────────────────────────────────────────────────────────────────────────

_pwd_ctx = CryptContext(schemes=["bcrypt"], deprecated="auto")


def hash_password(plain: str) -> str:
    """Return a bcrypt hash of *plain*."""
    return _pwd_ctx.hash(plain)


def verify_password(plain: str, hashed: str) -> bool:
    """Return True if *plain* matches the stored *hashed* password."""
    return _pwd_ctx.verify(plain, hashed)


# ─────────────────────────────────────────────────────────────────────────────
# 2. JWT helpers
# ─────────────────────────────────────────────────────────────────────────────

def _make_token(
    *,
    sub: str,
    audience: str,
    expire_minutes: int,
    extra_claims: dict[str, Any] | None = None,
) -> str:
    """
    Internal factory.  *sub* is always the string user ID.
    *audience* distinguishes access tokens from temp (2FA) tokens so a temp
    token can never be used as an access token and vice-versa.
    """
    now = datetime.now(timezone.utc)
    payload: dict[str, Any] = {
        "sub": sub,
        "aud": audience,
        "iat": now,
        "exp": now + timedelta(minutes=expire_minutes),
        # jti provides a unique token id — useful for future revocation
        "jti": secrets.token_hex(16),
    }
    if extra_claims:
        payload.update(extra_claims)
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def create_access_token(user: User) -> str:
    """
    Mint a full-access JWT for *user*.
    Extra claims: role, email — available without a DB round-trip in dependencies.
    """
    return _make_token(
        sub=str(user.id),
        audience=ACCESS_TOKEN_AUDIENCE,
        expire_minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES,
        extra_claims={"role": user.role.value, "email": user.email},
    )


def create_temp_token(user: User) -> str:
    """
    Mint a short-lived 2FA-challenge token.
    The *audience* field prevents it from being accepted by verify_access_token.
    """
    return _make_token(
        sub=str(user.id),
        audience=TEMP_TOKEN_AUDIENCE,
        expire_minutes=TEMP_TOKEN_EXPIRE_MINUTES,
    )


def _decode_token(token: str, audience: str) -> dict[str, Any]:
    """
    Decode and validate *token* for the given *audience*.
    Raises HTTPException 401 on any failure so callers stay clean.
    """
    try:
        return jwt.decode(
            token,
            settings.JWT_SECRET_KEY,
            algorithms=[settings.JWT_ALGORITHM],
            audience=audience,
        )
    except ExpiredSignatureError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token has expired.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    except JWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token.",
            headers={"WWW-Authenticate": "Bearer"},
        )


def decode_access_token(token: str) -> dict[str, Any]:
    return _decode_token(token, ACCESS_TOKEN_AUDIENCE)


def decode_temp_token(token: str) -> dict[str, Any]:
    return _decode_token(token, TEMP_TOKEN_AUDIENCE)


# ─────────────────────────────────────────────────────────────────────────────
# 3. TOTP helpers
# ─────────────────────────────────────────────────────────────────────────────

def generate_totp_secret() -> str:
    """Return a new base32-encoded 160-bit TOTP secret (pyotp default)."""
    return pyotp.random_base32()


def get_totp_provisioning_uri(secret: str, user_email: str) -> str:
    """
    Return an otpauth:// URI suitable for rendering as a QR code.
    The issuer label shown in authenticator apps is 'Rtech Tesora'.
    """
    totp = pyotp.TOTP(secret)
    return totp.provisioning_uri(name=user_email, issuer_name="Rtech Tesora")


def verify_totp(secret: str, code: str) -> bool:
    """
    Verify a 6-digit TOTP *code* against *secret*.
    valid_window=1 accepts one step (30 s) of clock drift in either direction.
    """
    totp = pyotp.TOTP(secret)
    return totp.verify(code, valid_window=1)


# ─────────────────────────────────────────────────────────────────────────────
# 4. Database helpers
# ─────────────────────────────────────────────────────────────────────────────

def get_user_by_email(db: Session, email: str) -> User | None:
    return db.query(User).filter(User.email == email.lower().strip()).first()


def get_user_by_id(db: Session, user_id: int) -> User | None:
    return db.query(User).filter(User.id == user_id).first()


def authenticate_user(db: Session, email: str, password: str) -> User | None:
    """
    Look up a user by *email* and verify *password*.
    Returns None (never raises) so callers decide the HTTP response.
    """
    user = get_user_by_email(db, email)
    if not user:
        return None
    if not verify_password(password, user.hashed_password):
        return None
    return user


# ─────────────────────────────────────────────────────────────────────────────
# 5. FastAPI security scheme
# ─────────────────────────────────────────────────────────────────────────────

_bearer = HTTPBearer(auto_error=False)


# ─────────────────────────────────────────────────────────────────────────────
# 6. Core dependencies
# ─────────────────────────────────────────────────────────────────────────────

def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    db: Session = Depends(get_db),
) -> User:
    """
    FastAPI dependency — requires a valid Bearer access token.

    Usage::

        @router.get("/me")
        def me(current_user: User = Depends(get_current_user)):
            ...

    Raises 401 if:
      • No Authorization header is present
      • Token is expired or malformed
      • Token audience is wrong (e.g. a temp 2FA token was supplied)
      • The user no longer exists or is inactive
    """
    if not credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    payload = decode_access_token(credentials.credentials)
    user_id_str: str | None = payload.get("sub")
    if not user_id_str:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token payload.")

    try:
        user_id = int(user_id_str)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token payload.")

    user = get_user_by_id(db, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found.")
    if not user.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Account is disabled.")

    return user


def get_optional_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    db: Session = Depends(get_db),
) -> User | None:
    """
    FastAPI dependency — returns the authenticated user or None for guests.

    Use on public endpoints that offer richer responses for authenticated users
    (e.g. showing discounted prices when an agent is logged in).

    Usage::

        @router.get("/products")
        def list_products(user: User | None = Depends(get_optional_user)):
            ...
    """
    if not credentials:
        return None
    try:
        return get_current_user(credentials=credentials, db=db)
    except HTTPException:
        return None


def require_roles(allowed_roles: list[UserRole]):
    """
    RBAC guard factory.  Returns a FastAPI dependency that calls
    get_current_user and then asserts the user's role is in *allowed_roles*.

    Usage::

        @router.delete("/users/{id}")
        def delete_user(
            _: User = Depends(require_roles([UserRole.admin])),
        ):
            ...

        @router.get("/dashboard")
        def dashboard(
            user: User = Depends(
                require_roles([UserRole.admin, UserRole.super_agent])
            ),
        ):
            ...
    """

    def _guard(current_user: User = Depends(get_current_user)) -> User:
        if current_user.role not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"This action requires one of the following roles: "
                    f"{[r.value for r in allowed_roles]}."
                ),
            )
        return current_user

    return _guard
