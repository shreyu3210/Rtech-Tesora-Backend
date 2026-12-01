"""
app/routers/auth.py
────────────────────
Authentication endpoints.

Endpoints
─────────
POST /auth/register        – Public. Creates an end_user account.
POST /auth/login           – Public. Returns access token or 2FA challenge.
POST /auth/2fa/verify      – Public. Exchanges temp_token + TOTP code for access token.
POST /auth/2fa/setup       – Authenticated. Generates a TOTP secret + QR URI.
POST /auth/2fa/enable      – Authenticated. Verifies first code and activates 2FA.
POST /auth/2fa/disable     – Authenticated (admin or self). Turns off 2FA.
GET  /auth/me              – Authenticated. Returns the caller's profile.

2FA flow overview
─────────────────

  Normal login (is_2fa_enabled = False):
      POST /auth/login  →  { access_token, token_type }

  2FA login (is_2fa_enabled = True):
      POST /auth/login  →  { requires_2fa: true, temp_token }
      POST /auth/2fa/verify { temp_token, code }  →  { access_token, token_type }

  2FA setup (first time):
      POST /auth/2fa/setup   →  { secret, provisioning_uri }   (store secret in DB)
      POST /auth/2fa/enable  { code }  →  { is_2fa_enabled: true }
"""

from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, EmailStr, field_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import User, UserRole
from app.services.auth_service import (
    authenticate_user,
    create_access_token,
    create_temp_token,
    decode_temp_token,
    generate_totp_secret,
    get_current_user,
    get_totp_provisioning_uri,
    get_user_by_email,
    get_user_by_id,
    hash_password,
    require_roles,
    verify_totp,
)

router = APIRouter(prefix="/auth", tags=["Auth"])


# ─────────────────────────────────────────────────────────────────────────────
# Pydantic schemas  (request & response)
# ─────────────────────────────────────────────────────────────────────────────

_PASSWORD_MIN = 8
_PASSWORD_RE = re.compile(r"^(?=.*[a-z])(?=.*[A-Z])(?=.*\d).+$")


class RegisterRequest(BaseModel):
    full_name: str
    email: EmailStr
    password: str
    phone: str | None = None

    @field_validator("password")
    @classmethod
    def _validate_password(cls, v: str) -> str:
        if len(v) < _PASSWORD_MIN:
            raise ValueError(f"Password must be at least {_PASSWORD_MIN} characters.")
        if not _PASSWORD_RE.match(v):
            raise ValueError(
                "Password must contain at least one uppercase letter, "
                "one lowercase letter, and one digit."
            )
        return v

    @field_validator("full_name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("full_name must not be blank.")
        if len(v) > 200:
            raise ValueError("full_name must be 200 characters or fewer.")
        return v


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class TwoFAVerifyRequest(BaseModel):
    temp_token: str
    code: str  # 6-digit TOTP code (string to preserve leading zeros)

    @field_validator("code")
    @classmethod
    def _validate_code(cls, v: str) -> str:
        v = v.strip()
        if not v.isdigit() or len(v) != 6:
            raise ValueError("code must be exactly 6 digits.")
        return v


class TwoFAEnableRequest(BaseModel):
    code: str

    @field_validator("code")
    @classmethod
    def _validate_code(cls, v: str) -> str:
        v = v.strip()
        if not v.isdigit() or len(v) != 6:
            raise ValueError("code must be exactly 6 digits.")
        return v


# ── Response helpers (keep passwords/secrets out of responses) ────────────────

class UserOut(BaseModel):
    id: int
    email: str
    full_name: str
    phone: str | None
    role: str
    state: str | None
    city_district: str | None
    referral_code: str | None
    is_2fa_enabled: bool
    is_active: bool

    model_config = {"from_attributes": True}


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserOut


class TwoFAChallengeResponse(BaseModel):
    requires_2fa: bool = True
    temp_token: str
    message: str = (
        "2FA is enabled on this account. "
        "Submit temp_token + your 6-digit TOTP code to POST /auth/2fa/verify."
    )


class TwoFASetupResponse(BaseModel):
    secret: str
    provisioning_uri: str
    message: str = (
        "Scan the provisioning_uri with your authenticator app, then call "
        "POST /auth/2fa/enable with a valid 6-digit code to activate 2FA."
    )


class GenericMessageResponse(BaseModel):
    message: str


class UpdateProfileRequest(BaseModel):
    full_name: str | None = None
    phone: str | None = None
    state: str | None = None
    city_district: str | None = None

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


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _user_out(user: User) -> UserOut:
    return UserOut.model_validate(user)


def _assert_active(user: User) -> None:
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Account is disabled. Contact an administrator.",
        )


# ─────────────────────────────────────────────────────────────────────────────
# POST /auth/register
# ─────────────────────────────────────────────────────────────────────────────

@router.post(
    "/register",
    response_model=TokenResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register a new end-user account",
)
def register(body: RegisterRequest, db: Session = Depends(get_db)) -> TokenResponse:
    """
    Public registration.  Always creates an *end_user* role.

    Agents and super-agents must be created by an admin via a separate
    privileged endpoint (to be added in the users router).
    """
    email = body.email.lower().strip()

    if get_user_by_email(db, email):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists.",
        )

    user = User(
        email=email,
        hashed_password=hash_password(body.password),
        full_name=body.full_name.strip(),
        phone=body.phone,
        role=UserRole.end_user,
        is_active=True,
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
            detail="An account with this email already exists.",
        )

    return TokenResponse(
        access_token=create_access_token(user),
        user=_user_out(user),
    )


# ─────────────────────────────────────────────────────────────────────────────
# POST /auth/login
# ─────────────────────────────────────────────────────────────────────────────

@router.post(
    "/login",
    summary="Log in and receive an access token (or a 2FA challenge)",
)
def login(body: LoginRequest, db: Session = Depends(get_db)):
    """
    Two possible responses:

    **Normal login** (2FA not enabled):
    ```json
    { "access_token": "...", "token_type": "bearer", "user": { ... } }
    ```

    **2FA required** (is_2fa_enabled = true):
    ```json
    { "requires_2fa": true, "temp_token": "...", "message": "..." }
    ```

    The `temp_token` is a 5-minute JWT with a distinct audience that can ONLY
    be consumed by `POST /auth/2fa/verify`.
    """
    user = authenticate_user(db, body.email, body.password)
    if not user:
        # Intentionally vague — don't reveal which field was wrong
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    _assert_active(user)

    if user.is_2fa_enabled:
        return TwoFAChallengeResponse(temp_token=create_temp_token(user))

    return TokenResponse(
        access_token=create_access_token(user),
        user=_user_out(user),
    )


# ─────────────────────────────────────────────────────────────────────────────
# POST /auth/2fa/verify
# ─────────────────────────────────────────────────────────────────────────────

@router.post(
    "/2fa/verify",
    response_model=TokenResponse,
    summary="Complete 2FA login by verifying a TOTP code",
)
def verify_2fa(body: TwoFAVerifyRequest, db: Session = Depends(get_db)) -> TokenResponse:
    """
    Accepts the `temp_token` from `/auth/login` together with the user's
    6-digit TOTP code.  On success returns a full-access Bearer token.
    """
    # Decode the temp token (raises 401 if expired/invalid/wrong audience)
    payload = decode_temp_token(body.temp_token)
    user_id_str: str | None = payload.get("sub")

    if not user_id_str:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token.")

    try:
        user_id = int(user_id_str)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token.")

    user = get_user_by_id(db, user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found.")

    _assert_active(user)

    if not user.is_2fa_enabled or not user.totp_secret:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="2FA is not enabled for this account.",
        )

    if not verify_totp(user.totp_secret, body.code):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired TOTP code.",
        )

    return TokenResponse(
        access_token=create_access_token(user),
        user=_user_out(user),
    )


# ─────────────────────────────────────────────────────────────────────────────
# POST /auth/2fa/setup
# ─────────────────────────────────────────────────────────────────────────────

@router.post(
    "/2fa/setup",
    response_model=TwoFASetupResponse,
    summary="Generate a TOTP secret and QR provisioning URI",
)
def setup_2fa(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> TwoFASetupResponse:
    """
    Generates a fresh TOTP secret and stores it on the user record (but does
    **not** enable 2FA yet).  The client should render `provisioning_uri` as a
    QR code for the user to scan with an authenticator app (Google Authenticator,
    Authy, etc.), then call `POST /auth/2fa/enable` with the first valid code.

    Calling this endpoint again replaces any previously generated but not-yet-
    enabled secret — idempotent for the setup flow.

    If 2FA is already enabled, the user must disable it first.
    """
    if current_user.is_2fa_enabled:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="2FA is already enabled. Disable it first to generate a new secret.",
        )

    secret = generate_totp_secret()
    current_user.totp_secret = secret
    db.commit()
    db.refresh(current_user)

    uri = get_totp_provisioning_uri(secret, current_user.email)
    return TwoFASetupResponse(secret=secret, provisioning_uri=uri)


# ─────────────────────────────────────────────────────────────────────────────
# POST /auth/2fa/enable
# ─────────────────────────────────────────────────────────────────────────────

@router.post(
    "/2fa/enable",
    response_model=GenericMessageResponse,
    summary="Activate 2FA after verifying the first TOTP code",
)
def enable_2fa(
    body: TwoFAEnableRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> GenericMessageResponse:
    """
    Verifies the 6-digit TOTP code from the authenticator app.  On success,
    sets `is_2fa_enabled = True` on the user record.

    Must call `POST /auth/2fa/setup` first to generate the secret.
    """
    if current_user.is_2fa_enabled:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="2FA is already enabled.",
        )

    if not current_user.totp_secret:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No TOTP secret found. Call POST /auth/2fa/setup first.",
        )

    if not verify_totp(current_user.totp_secret, body.code):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired TOTP code. Check your authenticator app clock.",
        )

    current_user.is_2fa_enabled = True
    db.commit()

    return GenericMessageResponse(
        message="Two-factor authentication has been enabled on your account."
    )


# ─────────────────────────────────────────────────────────────────────────────
# POST /auth/2fa/disable
# ─────────────────────────────────────────────────────────────────────────────

@router.post(
    "/2fa/disable",
    response_model=GenericMessageResponse,
    summary="Disable 2FA (requires a valid TOTP code for confirmation)",
)
def disable_2fa(
    body: TwoFAEnableRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> GenericMessageResponse:
    """
    Disables 2FA after the user confirms with one final valid TOTP code.
    This prevents an attacker who captured an access token from silently
    disabling 2FA.

    Admins can force-disable any user's 2FA via the users admin router
    (to be implemented).
    """
    if not current_user.is_2fa_enabled:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="2FA is not currently enabled.",
        )

    if not current_user.totp_secret:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No TOTP secret found — data inconsistency, contact an administrator.",
        )

    if not verify_totp(current_user.totp_secret, body.code):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired TOTP code.",
        )

    current_user.is_2fa_enabled = False
    current_user.totp_secret = None
    db.commit()

    return GenericMessageResponse(
        message="Two-factor authentication has been disabled on your account."
    )


# ─────────────────────────────────────────────────────────────────────────────
# GET /auth/me
# ─────────────────────────────────────────────────────────────────────────────

@router.get(
    "/me",
    response_model=UserOut,
    summary="Return the authenticated user's profile",
)
def me(current_user: User = Depends(get_current_user)) -> UserOut:
    """
    Lightweight endpoint to validate a token and fetch the caller's profile.
    Useful for the frontend to restore session state on page load.
    """
    return _user_out(current_user)


@router.patch(
    "/me",
    response_model=UserOut,
    summary="Update the authenticated user's profile details",
)
def update_me(
    body: UpdateProfileRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> UserOut:
    payload = body.model_dump(exclude_unset=True)
    if "full_name" in payload and payload["full_name"] is not None:
        current_user.full_name = payload["full_name"]
    if "phone" in payload:
        current_user.phone = payload["phone"].strip() if payload["phone"] else None
    if "state" in payload:
        current_user.state = payload["state"].strip() if payload["state"] else None
    if "city_district" in payload:
        current_user.city_district = (
            payload["city_district"].strip() if payload["city_district"] else None
        )

    db.commit()
    db.refresh(current_user)
    return _user_out(current_user)
