"""Regression tests for Resend-only Forgot Password 6-digit OTP flow.

Covers:
- Resend-only transport enforcement (no Brevo or SMTP fallback for password reset)
- 503 EMAIL_UNAVAILABLE when Resend is unconfigured (identical for known/unknown email)
- Cryptographic 6-digit OTP generation, Argon2 hashed storage in password_reset_otp,
  5-minute expiry, and Resend HTTP payload/headers (Idempotency-Key, retry logic)
- One-time OTP verification (/verify-otp) + reset-password completion (/reset-password)
- Maximum 5 failed verification attempts (locks and invalidates OTP)
- 60-second resend cooldown + per-email & per-IP rate limiting (anti-enumeration)
- Invalidating prior and remaining active OTPs on resend and password reset
- Zero secret/OTP leakage in HTTP responses and logs
- Admin settings health indicator reflecting Resend configuration
"""
from __future__ import annotations

import asyncio
import re
import uuid
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.core.config import app_settings, brevo_settings, resend_settings, smtp_settings
from app.core.database import get_async_session_context
from app.core.security import generate_jwt_token, hash_password, verify_password
from app.main import app
from app.models.base import AuditLog, Notification, PasswordResetOtp, User, utcnow
from app.services import transactional_email as tx

GENERIC_MESSAGE = "If the email is registered, a 6-digit verification code has been sent."
UNAVAILABLE_MESSAGE = "Password reset email is currently unavailable. Please contact the administrator."


class _FakeResponse:
    def __init__(self, status_code: int = 200, json_body: dict | None = None, headers: dict | None = None):
        self.status_code = status_code
        self._json_body = json_body if json_body is not None else {"id": f"re_msg_{uuid.uuid4().hex[:8]}"}
        self.headers = headers or {}
        self.text = ""

    def json(self):
        return self._json_body


class _FakeAsyncClient:
    calls: list[dict] = []
    responses: list[_FakeResponse | Exception] = []

    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, headers=None, json=None, **kwargs):
        _FakeAsyncClient.calls.append({"url": url, "headers": dict(headers or {}), "json": json})
        if _FakeAsyncClient.responses:
            nxt = _FakeAsyncClient.responses.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt
        return _FakeResponse(200, {"id": "re_email_123"})


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch):
    from app.api import deps as _deps
    from app.core import security_middleware as _sm

    _deps.rate_limit_state.counts.clear()
    if hasattr(_sm._rate_limiter, "_buckets"):
        _sm._rate_limiter._buckets.clear()
    _FakeAsyncClient.calls = []
    _FakeAsyncClient.responses = []

    def _boom(*args, **kwargs):
        raise AssertionError("Unexpected external HTTP call in test_password_reset.py")

    monkeypatch.setattr(httpx, "AsyncClient", _boom)
    yield
    _deps.rate_limit_state.counts.clear()
    if hasattr(_sm._rate_limiter, "_buckets"):
        _sm._rate_limiter._buckets.clear()


@pytest.fixture()
def temp_user():
    email = f"probe.{uuid.uuid4().hex[:10]}@gmail.com"
    uid = str(uuid.uuid4())

    async def _create():
        async with get_async_session_context() as db:
            db.add(User(
                id=uid,
                email=email,
                full_name="Probe User",
                password_hash=hash_password("secret123"),
                role="faculty",
                faculty_id=f"FAC-PROBE-{uuid.uuid4().hex[:6]}",
                is_active=True,
                status="active",
            ))
            await db.commit()

    async def _delete():
        async with get_async_session_context() as db:
            await db.execute(
                delete(AuditLog).where(
                    (AuditLog.actor_id == uid) | (AuditLog.entity_id == uid) | (AuditLog.target_id == uid)
                )
            )
            await db.execute(delete(Notification).where(Notification.user_id == uid))
            await db.execute(delete(PasswordResetOtp).where(PasswordResetOtp.user_id == uid))
            await db.execute(delete(User).where(User.id == uid))
            await db.commit()

    asyncio.run(_create())
    try:
        yield {"id": uid, "email": email}
    finally:
        asyncio.run(_delete())


def _otps_for(uid: str) -> list[PasswordResetOtp]:
    async def _q():
        async with get_async_session_context() as db:
            return (
                await db.execute(
                    select(PasswordResetOtp)
                    .where(PasswordResetOtp.user_id == uid)
                    .order_by(PasswordResetOtp.created_at.desc())
                )
            ).scalars().all()

    return asyncio.run(_q())


def _enable_resend(monkeypatch, responses: list | None = None):
    monkeypatch.setattr(resend_settings, "resend_api_key", "re_test_secret_key_value")
    monkeypatch.setattr(resend_settings, "resend_sender_email", "onboarding@resend.dev")
    monkeypatch.setattr(resend_settings, "resend_sender_name", "Faculty Patent Portal")
    monkeypatch.setattr(resend_settings, "otp_expiry_minutes", 5)
    monkeypatch.setattr(resend_settings, "otp_max_attempts", 5)
    monkeypatch.setattr(resend_settings, "otp_resend_cooldown_seconds", 60)
    monkeypatch.setattr(resend_settings, "resend_max_retries", 2)
    _FakeAsyncClient.calls = []
    _FakeAsyncClient.responses = list(responses or [])
    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)


def _extract_otp_from_resend_call(call_index: int = 0) -> str:
    payload = _FakeAsyncClient.calls[call_index]["json"]
    m = re.search(r"\b(\d{6})\b", payload["text"])
    assert m, f"6-digit OTP missing from email text: {payload['text']}"
    return m.group(1)


def _plant_otp(uid: str, email: str, otp: str = "123456", minutes_valid: float = 5.0, cooldown_secs: float = 0.0) -> str:
    row_id = str(uuid.uuid4())
    now = utcnow()

    async def _run():
        async with get_async_session_context() as db:
            db.add(PasswordResetOtp(
                id=row_id,
                user_id=uid,
                email=email.strip().lower(),
                otp_hash=hash_password(otp),
                attempts=0,
                max_attempts=5,
                expires_at=now + timedelta(minutes=minutes_valid),
                cooldown_until=now + timedelta(seconds=cooldown_secs),
                created_at=now,
            ))
            await db.commit()

    asyncio.run(_run())
    return row_id


def test_unconfigured_resend_returns_503_even_if_brevo_and_smtp_set(client, temp_user, monkeypatch):
    """Brevo and SMTP must NEVER be used for password reset."""
    import smtplib

    monkeypatch.setattr(resend_settings, "resend_api_key", "")
    monkeypatch.setattr(brevo_settings, "brevo_api_key", "xkeysib-unrelated")
    monkeypatch.setattr(brevo_settings, "brevo_sender_email", "unrelated@example.com")
    monkeypatch.setattr(smtp_settings, "smtp_enabled", True)
    monkeypatch.setattr(smtp_settings, "smtp_host", "smtp.example.test")

    def _smtp_boom(*args, **kwargs):
        raise AssertionError("SMTP must never be called for password reset")

    monkeypatch.setattr(smtplib, "SMTP", _smtp_boom)

    for email in (temp_user["email"], f"nobody.{uuid.uuid4().hex[:8]}@gmail.com"):
        r = client.post("/api/v1/auth/forgot-password", json={"email": email})
        assert r.status_code == 503, r.text
        assert r.json()["error"] == "EMAIL_UNAVAILABLE"
        assert r.json()["message"] == UNAVAILABLE_MESSAGE

    assert _otps_for(temp_user["id"]) == []


def test_forgot_password_sends_6_digit_otp_via_resend_and_stores_hash_only(client, temp_user, monkeypatch, caplog):
    import logging

    caplog.set_level(logging.DEBUG)
    _enable_resend(monkeypatch)

    r_reg = client.post("/api/v1/auth/forgot-password", json={"email": temp_user["email"]})
    assert r_reg.status_code == 200, r_reg.text
    assert r_reg.json() == {"message": GENERIC_MESSAGE, "resend_after_seconds": 60}

    r_unreg = client.post("/api/v1/auth/forgot-password", json={"email": f"nobody.{uuid.uuid4().hex[:8]}@gmail.com"})
    assert r_unreg.status_code == 200, r_unreg.text
    assert r_unreg.json() == r_reg.json()

    assert len(_FakeAsyncClient.calls) == 1
    sent = _FakeAsyncClient.calls[0]
    assert sent["url"] == "https://api.resend.com/emails"
    assert sent["headers"]["Authorization"] == "Bearer re_test_secret_key_value"
    assert sent["headers"]["Idempotency-Key"].startswith("password-reset-otp/")
    assert sent["json"]["from"] == "Faculty Patent Portal <onboarding@resend.dev>"
    assert sent["json"]["to"] == [temp_user["email"]]
    assert "/reset?token=" not in sent["json"]["html"]

    otp = _extract_otp_from_resend_call(0)
    assert otp not in r_reg.text
    assert "re_test_secret_key_value" not in r_reg.text
    assert otp not in caplog.text
    assert "re_test_secret_key_value" not in caplog.text

    rows = _otps_for(temp_user["id"])
    assert len(rows) == 1
    row = rows[0]
    assert row.otp_hash != otp
    assert verify_password(otp, row.otp_hash)
    assert row.used_at is None
    assert row.invalidated_at is None
    assert row.attempts == 0
    assert row.max_attempts == 5
    delta = row.expires_at - row.created_at
    assert timedelta(minutes=4, seconds=50) <= delta <= timedelta(minutes=5, seconds=5)


def test_two_step_otp_verification_and_reset_is_single_use(client, temp_user, monkeypatch):
    _enable_resend(monkeypatch)

    r_forgot = client.post("/api/v1/auth/forgot-password", json={"email": temp_user["email"]})
    assert r_forgot.status_code == 200
    otp = _extract_otp_from_resend_call(0)

    # First verification succeeds once
    r_ver = client.post("/api/v1/auth/verify-otp", json={"email": temp_user["email"], "otp": otp})
    assert r_ver.status_code == 200, r_ver.text
    assert r_ver.json()["verified"] is True
    reset_token = r_ver.json()["reset_token"]
    assert reset_token

    # One-time OTP verification: re-verifying same OTP fails
    r_ver2 = client.post("/api/v1/auth/verify-otp", json={"email": temp_user["email"], "otp": otp})
    assert r_ver2.status_code == 401, r_ver2.text

    # Complete reset
    r_rst = client.post(
        "/api/v1/auth/reset-password",
        json={"email": temp_user["email"], "reset_token": reset_token, "new_password": "NewPassword!99"},
    )
    assert r_rst.status_code == 200, r_rst.text

    # Replay fails
    r_replay = client.post(
        "/api/v1/auth/reset-password",
        json={"email": temp_user["email"], "reset_token": reset_token, "new_password": "AnotherPassword!1"},
    )
    assert r_replay.status_code == 401

    # DB state invalidated/used
    rows = _otps_for(temp_user["id"])
    assert rows[0].used_at is not None
    assert rows[0].invalidated_at is not None

    # Login preserves normal JWT flow: old fails, new works
    assert client.post("/api/v1/auth/login", json={"email": temp_user["email"], "password": "secret123"}).status_code == 401
    ok = client.post("/api/v1/auth/login", json={"email": temp_user["email"], "password": "NewPassword!99"})
    assert ok.status_code == 200, ok.text


def test_direct_otp_reset_invalidates_other_active_otps_and_enforces_expiry(client, temp_user, monkeypatch):
    _enable_resend(monkeypatch)
    stale_id = _plant_otp(temp_user["id"], temp_user["email"], otp="111111", minutes_valid=4.0, cooldown_secs=-10.0)
    real_id = _plant_otp(temp_user["id"], temp_user["email"], otp="654321", minutes_valid=5.0, cooldown_secs=-10.0)

    r_ok = client.post(
        "/api/v1/auth/reset-password",
        json={"email": temp_user["email"], "otp": "654321", "new_password": "DirectOtpPass!9"},
    )
    assert r_ok.status_code == 200, r_ok.text

    rows = {r.id: r for r in _otps_for(temp_user["id"])}
    assert rows[real_id].used_at is not None
    assert rows[real_id].invalidated_at is not None
    assert rows[stale_id].invalidated_at is not None

    # Expired OTP rejected
    _plant_otp(temp_user["id"], temp_user["email"], otp="222222", minutes_valid=-0.5, cooldown_secs=-10.0)
    r_exp = client.post("/api/v1/auth/verify-otp", json={"email": temp_user["email"], "otp": "222222"})
    assert r_exp.status_code == 401


def test_max_5_verification_attempts_locks_otp(client, temp_user):
    _plant_otp(temp_user["id"], temp_user["email"], otp="987654", minutes_valid=5.0, cooldown_secs=0.0)

    for attempt in range(5):
        r = client.post("/api/v1/auth/verify-otp", json={"email": temp_user["email"], "otp": "000000"})
        assert r.status_code == 401
        assert r.json()["message"] == "Invalid or expired verification code"

    rows = _otps_for(temp_user["id"])
    assert rows[0].attempts == 5
    assert rows[0].invalidated_at is not None

    # Even the real OTP is now permanently rejected
    r_real = client.post("/api/v1/auth/verify-otp", json={"email": temp_user["email"], "otp": "987654"})
    assert r_real.status_code == 401


def test_resend_cooldown_and_per_email_ip_limits_prevent_enumeration(client, temp_user, monkeypatch):
    _enable_resend(monkeypatch)
    unknown_email = f"nobody.{uuid.uuid4().hex[:8]}@gmail.com"

    # Both known & unknown emails get identical 200 first, then identical 429 on 60s cooldown
    for email in (temp_user["email"], unknown_email):
        r1 = client.post("/api/v1/auth/forgot-password", json={"email": email})
        assert r1.status_code == 200
        r2 = client.post("/api/v1/auth/forgot-password", json={"email": email})
        assert r2.status_code == 429
        assert r2.json()["retry_after_seconds"] == 60

    # Issuing a fresh OTP after clearing in-memory cooldown + DB cooldown invalidates the old OTP
    async def _expire_cooldown():
        async with get_async_session_context() as db:
            rows = (await db.execute(select(PasswordResetOtp).where(PasswordResetOtp.user_id == temp_user["id"]))).scalars().all()
            for r in rows:
                r.cooldown_until = utcnow() - timedelta(seconds=1)
            await db.commit()

    from app.api import deps as _deps
    _deps.rate_limit_state.counts.clear()
    asyncio.run(_expire_cooldown())

    r3 = client.post("/api/v1/auth/forgot-password", json={"email": temp_user["email"]})
    assert r3.status_code == 200
    rows = _otps_for(temp_user["id"])
    assert len(rows) == 2
    assert rows[0].invalidated_at is None
    assert rows[1].invalidated_at is not None

    # Hourly per-email limit (5/hr) enforced after 5 calls within the current window
    for idx in range(4):
        _deps.rate_limit_state.counts.pop(
            f"forgot:cooldown:{__import__('hashlib').sha256(temp_user['email'].lower().encode()).hexdigest()[:32]}",
            None,
        )
        asyncio.run(_expire_cooldown())
        rn = client.post("/api/v1/auth/forgot-password", json={"email": temp_user["email"]})
        assert rn.status_code == 200

    _deps.rate_limit_state.counts.pop(
        f"forgot:cooldown:{__import__('hashlib').sha256(temp_user['email'].lower().encode()).hexdigest()[:32]}",
        None,
    )
    asyncio.run(_expire_cooldown())
    r_cap = client.post("/api/v1/auth/forgot-password", json={"email": temp_user["email"]})
    assert r_cap.status_code == 429


def test_resend_transport_retries_429_and_5xx_never_retries_4xx(monkeypatch):
    _enable_resend(monkeypatch, responses=[
        _FakeResponse(429, {"message": "rate limited"}, headers={"Retry-After": "0.01"}),
        _FakeResponse(502, {"message": "bad gateway"}),
        _FakeResponse(200, {"id": "re_retried_ok"}),
    ])
    ok_res = asyncio.run(
        tx.send_reset_otp_via_resend("a@b.test", "123456", "Alice", idempotency_key="password-reset-otp/r1")
    )
    assert ok_res.accepted is True
    assert ok_res.message_id == "re_retried_ok"
    assert len(_FakeAsyncClient.calls) == 3

    _FakeAsyncClient.calls = []
    _FakeAsyncClient.responses = [_FakeResponse(401, {"message": "invalid api key"})]
    bad_res = asyncio.run(tx.send_reset_otp_via_resend("a@b.test", "123456", "Alice"))
    assert bad_res.accepted is False
    assert bad_res.status == "REJECTED"
    assert len(_FakeAsyncClient.calls) == 1


def test_admin_settings_email_health_reflects_resend_only(client, monkeypatch):
    adm_tok = generate_jwt_token(
        "adm-settings-probe",
        app_settings.secret_key,
        app_settings.jwt_algorithm,
        minutes=15,
        role="super_admin",
    )
    headers = {"Authorization": f"Bearer {adm_tok}"}

    monkeypatch.setattr(resend_settings, "resend_api_key", "")
    monkeypatch.setattr(brevo_settings, "brevo_api_key", "xkeysib-unrelated")
    monkeypatch.setattr(brevo_settings, "brevo_sender_email", "unrelated@example.com")
    r_off = client.get("/api/v1/admin/settings", headers=headers)
    assert r_off.status_code == 200
    assert r_off.json()["email"]["status"] == "DISABLED"
    assert r_off.json()["email"]["provider"] is None

    monkeypatch.setattr(resend_settings, "resend_api_key", "re_configured")
    monkeypatch.setattr(resend_settings, "resend_sender_email", "onboarding@resend.dev")
    r_on = client.get("/api/v1/admin/settings", headers=headers)
    assert r_on.status_code == 200
    mail = r_on.json()["email"]
    assert mail["status"] == "CONFIGURED"
    assert mail["provider"] == "resend"
    assert mail["otp_expiry_minutes"] == 5
    assert mail["otp_max_attempts"] == 5
    assert mail["otp_resend_cooldown_seconds"] == 60
    assert "re_configured" not in r_on.text
