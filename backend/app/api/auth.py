import hashlib
import re
import secrets
import uuid
from datetime import datetime, timedelta
from typing import Any

import structlog

from app.api.deps import check_rate_limit, get_current_user
from app.core.config import app_settings, rate_limit_settings, resend_settings
from app.core.database import get_async_session
from app.core.exceptions import AuthenticationError, PortalError, RateLimitError
from app.core.logging import log_audit
from app.services.transactional_email import (
    active_password_reset_provider,
    send_reset_otp_via_resend,
)
from app.core.security import (
    decode_jwt_token,
    generate_csrf_token,
    generate_jwt_token,
    hash_password,
    verify_password,
)
from app.models.base import PasswordResetOtp, User, utcnow

from fastapi import APIRouter, Depends, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, EmailStr
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession


logger = structlog.get_logger()

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class VerifyOtpRequest(BaseModel):
    email: EmailStr
    otp: str


class ResetPasswordRequest(BaseModel):
    email: EmailStr
    new_password: str
    otp: str | None = None
    reset_token: str | None = None


def _set_csrf_cookie(response: Response, csrf_token: str) -> None:
    """
    Set the CSRF token cookie.

    The CSRF token is intentionally NOT httpOnly because
    the frontend/client must be able to read it and send it
    through the X-CSRF-Token header.

    The cookie uses the same SameSite/Secure attributes as the auth cookie:
    cross-site production deployments (frontend and API on different
    domains) require SameSite=None + Secure, otherwise browsers never send
    the cookie on cross-site fetch and every state-changing request fails
    CSRF validation with 400.
    """

    response.set_cookie(
        key="csrf_token",
        value=csrf_token,
        httponly=False,
        secure=app_settings.cookie_secure,
        samesite=app_settings.cookie_samesite,
        path="/",
        max_age=app_settings.jwt_access_token_minutes * 60,
    )


def _set_auth_cookies(
    response: Response,
    token: str,
    csrf_token: str,
    refresh_token: str | None = None,
) -> None:
    """
    Set authentication and CSRF cookies.
    """

    response.set_cookie(
        key="access_token",
        value=token,
        httponly=True,
        secure=app_settings.cookie_secure,
        samesite=app_settings.cookie_samesite,
        path="/",
        max_age=app_settings.jwt_access_token_minutes * 60,
    )

    if refresh_token:
        response.set_cookie(
            key="refresh_token",
            value=refresh_token,
            httponly=True,
            secure=app_settings.cookie_secure,
            samesite=app_settings.cookie_samesite,
            path="/",
            max_age=app_settings.jwt_refresh_token_days * 86400,
        )

    _set_csrf_cookie(
        response,
        csrf_token,
    )


def _clear_auth_cookies(response: Response) -> None:
    """
    Clear authentication and CSRF cookies.

    Deletion must carry the same SameSite/Secure attributes the cookies
    were set with, otherwise browsers keep a SameSite=None; Secure cookie.
    """

    for key in ("access_token", "refresh_token", "csrf_token"):
        response.delete_cookie(
            key=key,
            path="/",
            secure=app_settings.cookie_secure,
            samesite=app_settings.cookie_samesite,
        )


@router.post("/login", status_code=status.HTTP_200_OK)
async def login(
    request: Request,
    body: LoginRequest,
    db: AsyncSession = Depends(get_async_session),
) -> Response:
    """
    Login endpoint.

    Verifies credentials, generates JWT + CSRF token,
    returns them in the response body, and sets cookies.
    """

    client_ip = request.client.host if request.client else "unknown"

    # E2E_TEST override: multiply the login rate limit by 100x so concurrent
    # Playwright workers don't exhaust the 10/IP/60s production limit.
    import os
    is_e2e = os.environ.get("E2E_TEST", "").strip() in ("1", "true", "yes") or os.environ.get("APP_ENV", "").strip().lower() == "e2e"
    login_limit = rate_limit_settings.login_per_ip * (10000 if is_e2e else 1)

    try:
        await check_rate_limit(
            key=f"login:{client_ip}",
            limit=login_limit,
            window_seconds=60,
        )
    except RateLimitError:
        return JSONResponse(
            status_code=429,
            content={
                "error": "RATE_LIMIT_EXCEEDED",
                "message": "Too many login attempts",
            },
        )

    result = await db.execute(
        select(User).where(User.email == body.email)
    )

    user = result.scalar_one_or_none()

    if not user:
        logger.info(
            "login_failed",
            email=body.email,
        )
        raise AuthenticationError(
            "Invalid email or password"
        )

    if not verify_password(
        body.password,
        user.password_hash or "",
    ):
        logger.info(
            "login_failed_wrong_password",
            email=body.email,
        )
        # D-005: must be byte-identical to the unknown-account message above.
        # Distinguishing them let an unauthenticated caller enumerate valid
        # accounts by observing which response they got, and the per-IP login
        # rate limit (10/min) still leaves enumeration practical. The
        # distinct log event above preserves the signal for defenders.
        raise AuthenticationError("Invalid email or password")

    if not user.is_active:
        raise AuthenticationError(
            "Account is deactivated"
        )

    token = generate_jwt_token(
        subject=user.id,
        secret=app_settings.secret_key,
        algorithm=app_settings.jwt_algorithm,
        minutes=app_settings.jwt_access_token_minutes,
        email=user.email,
        role=user.role,
        faculty_id=user.faculty_id or "",
        department_id=user.department_id or "",
        full_name=user.full_name,
        token_type="access",
    )

    refresh_token_val = generate_jwt_token(
        subject=user.id,
        secret=app_settings.secret_key,
        algorithm=app_settings.jwt_algorithm,
        minutes=app_settings.jwt_refresh_token_days * 24 * 60,
        email=user.email,
        role=user.role,
        faculty_id=user.faculty_id or "",
        department_id=user.department_id or "",
        full_name=user.full_name,
        token_type="refresh",
    )

    csrf_token = generate_csrf_token()

    response = JSONResponse(
        status_code=status.HTTP_200_OK,
        content={
            "access_token": token,
            "refresh_token": refresh_token_val,
            "token_type": "bearer",
            "expires_in": app_settings.jwt_access_token_minutes * 60,
            "csrf_token": csrf_token,
            "user": {
                "id": user.id,
                "email": user.email,
                "full_name": user.full_name,
                "role": user.role,
                "faculty_id": user.faculty_id,
                "department_id": user.department_id,
            },
        },
    )

    _set_auth_cookies(
        response,
        token,
        csrf_token,
        refresh_token=refresh_token_val,
    )

    logger.info(
        "login_success",
        user_id=user.id,
        role=user.role,
    )

    return response


@router.post("/logout")
async def logout(response: Response) -> dict[str, str]:
    """
    Logout endpoint.

    Clears authentication and CSRF cookies.
    """

    _clear_auth_cookies(response)

    return {
        "message": "Successfully logged out"
    }


@router.post("/refresh", status_code=status.HTTP_200_OK)
async def refresh_token(request: Request, db: AsyncSession = Depends(get_async_session)) -> Response:
    """
    Refresh JWT access token using a valid refresh token from cookie, header, or body.
    """

    token = None

    if request.headers.get("content-type", "").startswith("application/json"):
        try:
            body = await request.json()
            if isinstance(body, dict):
                token = body.get("refresh_token") or body.get("token")
        except Exception:
            pass

    if not token:
        token = request.cookies.get("refresh_token")

    if not token:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.lower().startswith("bearer "):
            token = auth_header[7:].strip()

    if not token:
        raise AuthenticationError("Authentication credentials missing")

    payload = decode_jwt_token(
        token,
        app_settings.secret_key,
        app_settings.jwt_algorithm,
    )

    if not payload:
        raise AuthenticationError(
            "Invalid or expired authentication token"
        )

    if payload.get("token_type") != "refresh":
        raise AuthenticationError(
            "Invalid token type: refresh token required"
        )

    subject = payload.get("sub")

    if not subject:
        raise AuthenticationError(
            "Invalid token payload: missing subject"
        )

    # Validate against active user record in database
    user = (await db.execute(select(User).where(User.id == subject))).scalar_one_or_none()
    if not user:
        raise AuthenticationError("User account not found")
    if not user.is_active:
        raise AuthenticationError("Account is deactivated")

    new_token = generate_jwt_token(
        subject=user.id,
        secret=app_settings.secret_key,
        algorithm=app_settings.jwt_algorithm,
        minutes=app_settings.jwt_access_token_minutes,
        email=user.email,
        role=user.role,
        faculty_id=user.faculty_id or "",
        department_id=user.department_id or "",
        full_name=user.full_name,
        token_type="access",
    )

    new_refresh_token = generate_jwt_token(
        subject=user.id,
        secret=app_settings.secret_key,
        algorithm=app_settings.jwt_algorithm,
        minutes=app_settings.jwt_refresh_token_days * 24 * 60,
        email=user.email,
        role=user.role,
        faculty_id=user.faculty_id or "",
        department_id=user.department_id or "",
        full_name=user.full_name,
        token_type="refresh",
    )

    csrf_token = (
        request.cookies.get("csrf_token")
        or generate_csrf_token()
    )

    response = JSONResponse(
        status_code=status.HTTP_200_OK,
        content={
            "access_token": new_token,
            "refresh_token": new_refresh_token,
            "token_type": "bearer",
            "expires_in": app_settings.jwt_access_token_minutes * 60,
            "csrf_token": csrf_token,
            "user": {
                "id": user.id,
                "email": user.email,
                "full_name": user.full_name,
                "role": user.role,
                "faculty_id": user.faculty_id,
                "department_id": user.department_id,
            },
        },
    )

    _set_auth_cookies(
        response,
        new_token,
        csrf_token,
        refresh_token=new_refresh_token,
    )

    return response


@router.get("/me", status_code=status.HTTP_200_OK)
async def me(
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    """
    Get current authenticated user information.
    """

    return current_user


@router.post("/csrf", status_code=status.HTTP_200_OK)
async def get_csrf_token(response: Response) -> dict[str, str]:
    """
    Generate and set a CSRF token.

    The token is returned in the response body and stored
    in a non-httpOnly cookie. The client must send the same
    token through the X-CSRF-Token header for state-changing
    API requests.
    """

    csrf_token = generate_csrf_token()

    _set_csrf_cookie(
        response,
        csrf_token,
    )

    logger.debug(
        "csrf_token_generated"
    )

    return {
        "csrf_token": csrf_token
    }


_GENERIC_OTP_MESSAGE = "If the email is registered, a 6-digit verification code has been sent."
_INVALID_OTP_MESSAGE = "Invalid or expired verification code"


def _normalize_email(email: str) -> str:
    return email.strip().lower()


def _email_limit_digest(normalized_email: str) -> str:
    return hashlib.sha256(normalized_email.encode("utf-8")).hexdigest()[:32]


def _cooldown_response(seconds: int) -> JSONResponse:
    return JSONResponse(
        status_code=429,
        content={
            "error": "RATE_LIMIT_EXCEEDED",
            "message": f"Please wait {seconds} seconds before requesting another verification code.",
            "retry_after_seconds": seconds,
        },
        headers={"Retry-After": str(seconds)},
    )


@router.post("/forgot-password", status_code=status.HTTP_200_OK, response_model=None)
async def forgot_password(
    request: Request,
    body: ForgotPasswordRequest,
    db: AsyncSession = Depends(get_async_session),
) -> Any:
    """
    Request a 6-digit OTP for password reset, delivered exclusively via Resend.

    Privacy: when Resend is configured, returns identical responses and cooldown
    throttles regardless of whether the email exists, preventing account
    enumeration. When Resend is unconfigured, returns 503 EMAIL_UNAVAILABLE.
    """
    import os

    client_ip = request.client.host if request.client else "unknown"
    normalized_email = _normalize_email(str(body.email))
    email_digest = _email_limit_digest(normalized_email)

    is_e2e = os.environ.get("E2E_TEST", "").strip() in ("1", "true", "yes") or os.environ.get("APP_ENV", "").strip().lower() == "e2e"
    forgot_ip_limit = rate_limit_settings.login_per_ip * (10000 if is_e2e else 1)

    try:
        await check_rate_limit(
            key=f"forgot:ip:{client_ip}",
            limit=forgot_ip_limit,
            window_seconds=60,
        )
    except RateLimitError:
        return JSONResponse(
            status_code=429,
            content={
                "error": "RATE_LIMIT_EXCEEDED",
                "message": "Too many attempts. Please try again later.",
            },
        )

    provider = active_password_reset_provider()
    if provider != "resend":
        logger.info("password_reset_unavailable", reason="resend not configured")
        return JSONResponse(
            status_code=503,
            content={
                "error": "EMAIL_UNAVAILABLE",
                "message": (
                    "Password reset email is currently unavailable. "
                    "Please contact the administrator."
                ),
            },
        )

    cooldown_seconds = max(int(resend_settings.otp_resend_cooldown_seconds), 1)
    try:
        await check_rate_limit(
            key=f"forgot:cooldown:{email_digest}",
            limit=1,
            window_seconds=cooldown_seconds,
        )
    except RateLimitError:
        return _cooldown_response(cooldown_seconds)

    try:
        await check_rate_limit(
            key=f"forgot:email:{email_digest}",
            limit=5,
            window_seconds=3600,
        )
    except RateLimitError:
        return JSONResponse(
            status_code=429,
            content={
                "error": "RATE_LIMIT_EXCEEDED",
                "message": "Too many attempts. Please try again later.",
            },
        )

    result = await db.execute(
        select(User).where(func.lower(User.email) == normalized_email)
    )
    user = result.scalar_one_or_none()

    if user and user.is_active:
        now = utcnow()
        # Persistent DB cooldown check (multi-worker / restart safe)
        existing_cooldown = (
            await db.execute(
                select(PasswordResetOtp)
                .where(
                    PasswordResetOtp.user_id == user.id,
                    PasswordResetOtp.used_at.is_(None),
                    PasswordResetOtp.invalidated_at.is_(None),
                    PasswordResetOtp.cooldown_until > now,
                )
                .order_by(PasswordResetOtp.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if existing_cooldown is not None:
            remaining = max(1, int((existing_cooldown.cooldown_until - now).total_seconds()))
            return _cooldown_response(remaining)

        # Invalidate any prior open OTPs for this user before issuing a fresh one.
        await db.execute(
            update(PasswordResetOtp)
            .where(
                PasswordResetOtp.user_id == user.id,
                PasswordResetOtp.used_at.is_(None),
                PasswordResetOtp.invalidated_at.is_(None),
            )
            .values(invalidated_at=now)
        )

        otp = f"{secrets.randbelow(1_000_000):06d}"
        otp_id = str(uuid.uuid4())
        expiry_minutes = max(int(resend_settings.otp_expiry_minutes), 1)
        max_attempts = max(int(resend_settings.otp_max_attempts), 1)

        otp_row = PasswordResetOtp(
            id=otp_id,
            user_id=user.id,
            email=normalized_email,
            otp_hash=hash_password(otp),
            attempts=0,
            max_attempts=max_attempts,
            expires_at=now + timedelta(minutes=expiry_minutes),
            cooldown_until=now + timedelta(seconds=cooldown_seconds),
            created_at=now,
        )
        db.add(otp_row)
        await db.commit()

        send_result = await send_reset_otp_via_resend(
            to_email=user.email,
            otp=otp,
            user_name=user.full_name or user.email,
            idempotency_key=f"password-reset-otp/{otp_id}",
        )
        email_sent = send_result.accepted

        if email_sent:
            log_audit(
                actor="system",
                action="PASSWORD_RESET_OTP_SENT",
                target_type="user",
                target_id=user.id,
                status="success",
                extra={"email_provider": "resend", "message_id": send_result.message_id},
            )
        else:
            log_audit(
                actor="system",
                action="PASSWORD_RESET_OTP_FAILED",
                target_type="user",
                target_id=user.id,
                status="error",
                extra={"email_provider": "resend", "reason": send_result.reason, "http_status": send_result.http_status},
            )

        logger.info(
            "password_reset_otp_requested",
            user_id=user.id,
            email_sent=email_sent,
        )

    return {
        "message": _GENERIC_OTP_MESSAGE,
        "resend_after_seconds": cooldown_seconds,
    }


@router.post("/verify-otp", status_code=status.HTTP_200_OK)
async def verify_reset_otp(
    request: Request,
    body: VerifyOtpRequest,
    db: AsyncSession = Depends(get_async_session),
) -> dict[str, Any]:
    """Verify a 6-digit password-reset OTP once and issue a single-use reset token."""
    import os

    client_ip = request.client.host if request.client else "unknown"
    is_e2e = os.environ.get("E2E_TEST", "").strip() in ("1", "true", "yes") or os.environ.get("APP_ENV", "").strip().lower() == "e2e"
    try:
        await check_rate_limit(
            key=f"verify-otp:ip:{client_ip}",
            limit=max(rate_limit_settings.login_per_ip * (10000 if is_e2e else 1), 10),
            window_seconds=60,
        )
    except RateLimitError:
        raise PortalError(
            message="Too many attempts. Please try again later.",
            error_code="RATE_LIMIT_EXCEEDED",
            status_code=429,
        )

    otp_code = (body.otp or "").strip()
    if not re.fullmatch(r"\d{6}", otp_code):
        raise PortalError(
            message="Verification code must be 6 digits.",
            error_code="VALIDATION_ERROR",
            status_code=422,
        )

    normalized_email = _normalize_email(str(body.email))
    now = utcnow()
    otp_row = (
        await db.execute(
            select(PasswordResetOtp)
            .where(
                PasswordResetOtp.email == normalized_email,
                PasswordResetOtp.used_at.is_(None),
                PasswordResetOtp.invalidated_at.is_(None),
            )
            .order_by(PasswordResetOtp.created_at.desc())
            .limit(1)
            .with_for_update()
        )
    ).scalar_one_or_none()

    if otp_row is None:
        raise AuthenticationError(_INVALID_OTP_MESSAGE)

    if now > otp_row.expires_at:
        otp_row.invalidated_at = now
        await db.commit()
        raise AuthenticationError(_INVALID_OTP_MESSAGE)

    # One-time OTP verification enforcement: reject re-verification.
    if otp_row.verified_at is not None or otp_row.attempts >= otp_row.max_attempts:
        if otp_row.attempts >= otp_row.max_attempts and otp_row.invalidated_at is None:
            otp_row.invalidated_at = now
            await db.commit()
        raise AuthenticationError(_INVALID_OTP_MESSAGE)

    if not verify_password(otp_code, otp_row.otp_hash):
        otp_row.attempts += 1
        if otp_row.attempts >= otp_row.max_attempts:
            otp_row.invalidated_at = now
        await db.commit()
        raise AuthenticationError(_INVALID_OTP_MESSAGE)

    reset_token = secrets.token_urlsafe(32)
    otp_row.verified_at = now
    otp_row.reset_token_hash = hash_password(reset_token)
    await db.commit()

    return {
        "verified": True,
        "reset_token": reset_token,
        "message": "Verification code confirmed. You may now set a new password.",
    }


@router.post("/reset-password", status_code=status.HTTP_200_OK)
async def reset_password(
    body: ResetPasswordRequest,
    db: AsyncSession = Depends(get_async_session),
) -> dict[str, str]:
    """Reset password using either a verified reset_token or an unverified 6-digit OTP."""
    if len(body.new_password) < 6:
        raise PortalError(
            message="Password must be at least 6 characters",
            error_code="VALIDATION_ERROR",
            status_code=422,
        )

    if not body.reset_token and not body.otp:
        raise PortalError(
            message="Verification code or reset token is required",
            error_code="VALIDATION_ERROR",
            status_code=422,
        )

    normalized_email = _normalize_email(str(body.email))
    now = utcnow()
    otp_row = (
        await db.execute(
            select(PasswordResetOtp)
            .where(
                PasswordResetOtp.email == normalized_email,
                PasswordResetOtp.used_at.is_(None),
                PasswordResetOtp.invalidated_at.is_(None),
            )
            .order_by(PasswordResetOtp.created_at.desc())
            .limit(1)
            .with_for_update()
        )
    ).scalar_one_or_none()

    if otp_row is None:
        raise AuthenticationError(_INVALID_OTP_MESSAGE)

    if now > otp_row.expires_at or otp_row.attempts >= otp_row.max_attempts:
        otp_row.invalidated_at = now
        await db.commit()
        raise AuthenticationError(_INVALID_OTP_MESSAGE)

    if body.reset_token:
        valid = (
            otp_row.verified_at is not None
            and bool(otp_row.reset_token_hash)
            and verify_password(body.reset_token, otp_row.reset_token_hash)
        )
        if not valid:
            otp_row.attempts += 1
            if otp_row.attempts >= otp_row.max_attempts:
                otp_row.invalidated_at = now
            await db.commit()
            raise AuthenticationError(_INVALID_OTP_MESSAGE)
    else:
        otp_code = (body.otp or "").strip()
        if not re.fullmatch(r"\d{6}", otp_code):
            otp_row.attempts += 1
            if otp_row.attempts >= otp_row.max_attempts:
                otp_row.invalidated_at = now
            await db.commit()
            raise AuthenticationError(_INVALID_OTP_MESSAGE)
        if otp_row.verified_at is not None or not verify_password(otp_code, otp_row.otp_hash):
            otp_row.attempts += 1
            if otp_row.attempts >= otp_row.max_attempts:
                otp_row.invalidated_at = now
            await db.commit()
            raise AuthenticationError(_INVALID_OTP_MESSAGE)

    user = (
        await db.execute(select(User).where(User.id == otp_row.user_id))
    ).scalar_one_or_none()
    if not user or not user.is_active:
        otp_row.invalidated_at = now
        await db.commit()
        raise AuthenticationError(_INVALID_OTP_MESSAGE)

    user.password_hash = hash_password(body.new_password)
    otp_row.verified_at = otp_row.verified_at or now
    otp_row.used_at = now
    otp_row.invalidated_at = now

    # Invalidate every remaining active OTP row for this user upon password reset.
    await db.execute(
        update(PasswordResetOtp)
        .where(
            PasswordResetOtp.user_id == user.id,
            PasswordResetOtp.invalidated_at.is_(None),
        )
        .values(invalidated_at=now)
    )

    await db.commit()

    log_audit(
        actor=user.id,
        action="PASSWORD_RESET_COMPLETED",
        target_type="user",
        target_id=user.id,
        status="success",
    )

    logger.info(
        "password_reset_completed",
        user_id=user.id,
    )

    return {
        "message": "Password has been reset successfully. You can now log in with your new password."
    }