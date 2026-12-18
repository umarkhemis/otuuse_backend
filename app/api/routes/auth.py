

"""
app/api/routes/auth.py
----------------------
Password-based authentication for passengers, drivers and administrators.

Features:
- Passenger registration
- Universal password login
- Password changes
- Forgot/reset password
- Refresh-token rotation
- Logout and token revocation
- FCM push-token registration and removal
"""

import secrets
import uuid
from datetime import datetime, timezone
from typing import Annotated, Optional

import phonenumbers
from fastapi import APIRouter, Depends, HTTPException
from jose import JWTError, jwt as jose_jwt
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_current_user
from app.core.config import settings
from app.core.logging import get_logger
from app.core.security import (
    create_access_token,
    create_refresh_token,
    decode_token,
    hash_otp,
    hash_password,
    verify_password,
)
from app.db.session import get_db
from app.models.models import PushToken, RefreshToken, User, UserRole
from app.services.cache import get_redis
from app.services.crud import get_user_by_id, get_user_by_phone, create_user

logger = get_logger(__name__)

router = APIRouter(prefix="/auth", tags=["Authentication"])


# ============================================================
# REQUEST AND RESPONSE SCHEMAS
# ============================================================

class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    role: str
    user_id: str
    name: str = ""
    must_change_password: bool = False
    is_super_admin: bool = False


class RegisterBody(BaseModel):
    phone_number: str
    name: str = Field(..., min_length=2, max_length=150)
    password: str = Field(..., min_length=6)


class LoginBody(BaseModel):
    phone_number: str
    password: str = Field(..., min_length=1)


class ChangePasswordBody(BaseModel):
    old_password: str
    new_password: str = Field(..., min_length=6)


class ForgotPasswordBody(BaseModel):
    phone_number: str


class ResetPasswordBody(BaseModel):
    phone_number: str
    code: str = Field(..., min_length=6, max_length=6)
    new_password: str = Field(..., min_length=6)


class RefreshBody(BaseModel):
    refresh_token: str


class LogoutBody(BaseModel):
    refresh_token: str
    fcm_token: Optional[str] = None


class RegisterPushTokenBody(BaseModel):
    fcm_token: str
    device_type: str = "android"


# ============================================================
# HELPERS
# ============================================================

def normalize_phone_number(phone_number: str) -> str:
    """Validate and normalize a Ugandan phone number to E.164."""

    try:
        parsed = phonenumbers.parse(phone_number, "UG")

        if not phonenumbers.is_valid_number(parsed):
            raise ValueError("Invalid phone number")

        return phonenumbers.format_number(
            parsed,
            phonenumbers.PhoneNumberFormat.E164,
        )

    except Exception:
        raise HTTPException(
            status_code=400,
            detail="Invalid phone number",
        )


def get_role_string(user: User) -> str:
    """Return the user's role as a string."""

    return (
        user.role.value
        if hasattr(user.role, "value")
        else str(user.role)
    )


def is_super_admin(user: User) -> bool:
    """Check whether the user matches the configured super-admin phone."""

    return bool(
        settings.SUPER_ADMIN_PHONE
        and user.phone_number == settings.SUPER_ADMIN_PHONE
    )


async def _build_token_response(
    user: User,
    db: AsyncSession,
) -> TokenResponse:
    """Create and persist a new access/refresh token pair."""

    now = datetime.now(timezone.utc)

    user.is_verified = True
    user.last_seen_at = now

    role = get_role_string(user)

    access_token = create_access_token(
        subject=str(user.id),
        role=role,
    )

    refresh_token = create_refresh_token(
        subject=str(user.id),
        role=role,
    )

    payload = jose_jwt.decode(
        refresh_token,
        settings.APP_SECRET_KEY,
        algorithms=[settings.JWT_ALGORITHM],
    )

    db.add(
        RefreshToken(
            user_id=user.id,
            token_hash=hash_otp(refresh_token),
            jti=payload["jti"],
            expires_at=datetime.fromtimestamp(
                payload["exp"],
                tz=timezone.utc,
            ),
        )
    )

    await db.commit()

    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        role=role,
        user_id=str(user.id),
        name=user.name or "",
        must_change_password=bool(
            getattr(user, "must_change_password", False)
        ),
        is_super_admin=is_super_admin(user),
    )


# ============================================================
# REGISTRATION
# ============================================================

@router.post("/register", response_model=TokenResponse)
async def register(
    body: RegisterBody,
    db: AsyncSession = Depends(get_db),
):
    """Register a new passenger using a phone number and password."""

    normalized = normalize_phone_number(body.phone_number)

    existing = await get_user_by_phone(
        phone_number=normalized,
        db=db,
    )

    if existing:
        raise HTTPException(
            status_code=409,
            detail="An account with this number already exists. Please log in.",
        )

    user = await create_user(
        phone_number=normalized,
        name=body.name.strip(),
        role=UserRole.PASSENGER.value,
        db=db,
        password_hash=hash_password(body.password),
    )

    return await _build_token_response(user, db)


# ============================================================
# LOGIN
# ============================================================

@router.post("/login", response_model=TokenResponse)
async def login(
    body: LoginBody,
    db: AsyncSession = Depends(get_db),
):
    """Universal password login for passengers, drivers and admins."""

    normalized = normalize_phone_number(body.phone_number)

    user = await get_user_by_phone(
        phone_number=normalized,
        db=db,
    )

    if not user:
        raise HTTPException(
            status_code=401,
            detail="Invalid phone number or password",
        )

    if not user.password_hash:
        raise HTTPException(
            status_code=401,
            detail=(
                "This account does not have a password configured. "
                "Please contact the administrator."
            ),
        )

    if not verify_password(body.password, user.password_hash):
        raise HTTPException(
            status_code=401,
            detail="Invalid phone number or password",
        )

    if not user.is_active:
        raise HTTPException(
            status_code=403,
            detail="Your account has been suspended. Contact the administrator.",
        )

    return await _build_token_response(user, db)


# ============================================================
# CHANGE PASSWORD
# ============================================================

@router.post("/change-password")
async def change_password(
    body: ChangePasswordBody,
    current_user: Annotated[User, Depends(get_current_user)],
    db: AsyncSession = Depends(get_db),
):
    """Change the authenticated user's password."""

    if not current_user.password_hash:
        raise HTTPException(
            status_code=400,
            detail="No existing password is configured for this account.",
        )

    if not verify_password(
        body.old_password,
        current_user.password_hash,
    ):
        raise HTTPException(
            status_code=401,
            detail="Current password is incorrect",
        )

    current_user.password_hash = hash_password(body.new_password)
    current_user.must_change_password = False

    await db.commit()

    return {
        "message": "Password updated successfully"
    }


# ============================================================
# FORGOT PASSWORD
# ============================================================

@router.post("/forgot-password")
async def forgot_password(
    body: ForgotPasswordBody,
    db: AsyncSession = Depends(get_db),
):
    """
    Generate a password-reset code.

    In development, the code is returned for testing.
    In production, it is delivered through the configured SMS service.
    """

    normalized = normalize_phone_number(body.phone_number)

    user = await get_user_by_phone(
        phone_number=normalized,
        db=db,
    )

    # Do not reveal whether the phone number has an account.
    if not user:
        return {
            "message": (
                "If an account exists with this number, "
                "password-reset instructions will be sent."
            )
        }

    code = str(secrets.randbelow(900000) + 100000)

    redis = await get_redis()

    await redis.setex(
        f"pwd_reset:{normalized}",
        3600,
        code,
    )

    if settings.is_development:
        logger.info(
            "PASSWORD_RESET_CODE_GENERATED",
            phone=normalized,
        )

        return {
            "message": "Password-reset code generated.",
            "code": code,
            "expires_minutes": 60,
        }

    try:
        from app.services.sms import sms_service

        await sms_service.send(
            phone=normalized,
            message=(
                f"Your Otuuse password-reset code is: {code}. "
                "It expires in 60 minutes."
            ),
        )

    except Exception:
        await redis.delete(f"pwd_reset:{normalized}")

        logger.exception(
            "PASSWORD_RESET_SMS_FAILED",
            phone=normalized,
        )

        raise HTTPException(
            status_code=503,
            detail="Unable to send password-reset instructions. Please try again.",
        )

    return {
        "message": (
            "If an account exists with this number, "
            "password-reset instructions will be sent."
        )
    }


# ============================================================
# RESET PASSWORD
# ============================================================

@router.post("/reset-password")
async def reset_password(
    body: ResetPasswordBody,
    db: AsyncSession = Depends(get_db),
):
    """Verify a password-reset code and update the user's password."""

    normalized = normalize_phone_number(body.phone_number)

    redis = await get_redis()

    stored_code = await redis.get(
        f"pwd_reset:{normalized}"
    )

    if not stored_code or stored_code != body.code:
        raise HTTPException(
            status_code=400,
            detail="Invalid or expired reset code",
        )

    user = await get_user_by_phone(
        phone_number=normalized,
        db=db,
    )

    if not user:
        raise HTTPException(
            status_code=400,
            detail="Invalid or expired reset code",
        )

    user.password_hash = hash_password(body.new_password)
    user.must_change_password = False

    # Revoke existing refresh tokens after password reset.
    await db.execute(
        update(RefreshToken)
        .where(
            RefreshToken.user_id == user.id,
            RefreshToken.revoked_at.is_(None),
        )
        .values(revoked_at=datetime.now(timezone.utc))
    )

    await db.commit()

    await redis.delete(f"pwd_reset:{normalized}")

    return {
        "message": (
            "Password reset successfully. "
            "Please log in with your new password."
        )
    }


# ============================================================
# REFRESH ACCESS TOKEN
# ============================================================

@router.post("/refresh", response_model=TokenResponse)
async def refresh_access_token(
    body: RefreshBody,
    db: AsyncSession = Depends(get_db),
):
    """Validate and rotate a refresh token."""

    try:
        payload = decode_token(body.refresh_token)

    except JWTError:
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired refresh token",
        )

    if payload.get("type") != "refresh":
        raise HTTPException(
            status_code=401,
            detail="Invalid token type",
        )

    jti = payload.get("jti")
    user_id = payload.get("sub")

    if not jti or not user_id:
        raise HTTPException(
            status_code=401,
            detail="Invalid refresh token",
        )

    try:
        parsed_user_id = uuid.UUID(user_id)
    except (ValueError, TypeError):
        raise HTTPException(
            status_code=401,
            detail="Invalid refresh token",
        )

    # Lock the stored token row to prevent concurrent rotation.
    result = await db.execute(
        select(RefreshToken)
        .where(RefreshToken.jti == jti)
        .with_for_update()
    )

    stored = result.scalar_one_or_none()

    now = datetime.now(timezone.utc)

    if not stored:
        raise HTTPException(
            status_code=401,
            detail="Refresh token is no longer valid",
        )

    stored_expires_at = stored.expires_at

    if stored_expires_at.tzinfo is None:
        stored_expires_at = stored_expires_at.replace(
            tzinfo=timezone.utc
        )

    if (
        stored.revoked_at is not None
        or stored_expires_at <= now
        or stored.user_id != parsed_user_id
        or stored.token_hash != hash_otp(body.refresh_token)
    ):
        raise HTTPException(
            status_code=401,
            detail="Refresh token is no longer valid",
        )

    user = await get_user_by_id(
        user_id=parsed_user_id,
        db=db,
    )

    if not user or not user.is_active:
        raise HTTPException(
            status_code=401,
            detail="Account is inactive",
        )

    # Revoke old token.
    stored.revoked_at = now

    role = get_role_string(user)

    new_access = create_access_token(
        subject=str(user.id),
        role=role,
    )

    new_refresh = create_refresh_token(
        subject=str(user.id),
        role=role,
    )

    new_payload = jose_jwt.decode(
        new_refresh,
        settings.APP_SECRET_KEY,
        algorithms=[settings.JWT_ALGORITHM],
    )

    db.add(
        RefreshToken(
            user_id=user.id,
            token_hash=hash_otp(new_refresh),
            jti=new_payload["jti"],
            expires_at=datetime.fromtimestamp(
                new_payload["exp"],
                tz=timezone.utc,
            ),
        )
    )

    await db.commit()

    return TokenResponse(
        access_token=new_access,
        refresh_token=new_refresh,
        role=role,
        user_id=str(user.id),
        name=user.name or "",
        must_change_password=bool(
            getattr(user, "must_change_password", False)
        ),
        is_super_admin=is_super_admin(user),
    )


# ============================================================
# LOGOUT
# ============================================================

@router.post("/logout")
async def logout(
    body: LogoutBody,
    current_user: Annotated[User, Depends(get_current_user)],
    db: AsyncSession = Depends(get_db),
):
    """Revoke the current user's refresh token and optional FCM token."""

    try:
        payload = decode_token(body.refresh_token)

        if payload.get("type") != "refresh":
            raise HTTPException(
                status_code=400,
                detail="Invalid refresh token",
            )

        jti = payload.get("jti")

    except JWTError:
        raise HTTPException(
            status_code=400,
            detail="Invalid refresh token",
        )

    if jti:
        await db.execute(
            update(RefreshToken)
            .where(
                RefreshToken.jti == jti,
                RefreshToken.user_id == current_user.id,
            )
            .values(
                revoked_at=datetime.now(timezone.utc)
            )
        )

    if body.fcm_token:
        await db.execute(
            update(PushToken)
            .where(
                PushToken.user_id == current_user.id,
                PushToken.fcm_token == body.fcm_token,
            )
            .values(is_active=False)
        )

    await db.commit()

    return {
        "message": "Logged out successfully"
    }


# ============================================================
# PUSH NOTIFICATION TOKENS
# ============================================================

@router.post("/push-token")
async def register_push_token(
    body: RegisterPushTokenBody,
    current_user: Annotated[User, Depends(get_current_user)],
    db: AsyncSession = Depends(get_db),
):
    """Register or update an FCM device token."""

    device_type = body.device_type.lower()

    if device_type not in ("android", "ios"):
        raise HTTPException(
            status_code=400,
            detail="Device type must be android or ios",
        )

    stmt = pg_insert(PushToken).values(
        id=uuid.uuid4(),
        user_id=current_user.id,
        fcm_token=body.fcm_token,
        device_type=device_type,
        is_active=True,
    ).on_conflict_do_update(
        index_elements=["user_id", "fcm_token"],
        set_={
            "is_active": True,
            "device_type": device_type,
            "updated_at": datetime.now(timezone.utc),
        },
    )

    await db.execute(stmt)
    await db.commit()

    return {
        "message": "Push token registered successfully"
    }


@router.delete("/push-token")
async def unregister_push_token(
    fcm_token: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: AsyncSession = Depends(get_db),
):
    """Deactivate an FCM device token."""

    await db.execute(
        update(PushToken)
        .where(
            PushToken.user_id == current_user.id,
            PushToken.fcm_token == fcm_token,
        )
        .values(is_active=False)
    )

    await db.commit()

    return {
        "message": "Push token unregistered successfully"
    }
