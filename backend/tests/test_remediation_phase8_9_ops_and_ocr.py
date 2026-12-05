"""Phase 8 & Phase 9 remediation tests: OCR evaluation benchmark, transactional email /
reset-token lifecycle, storage error-cleanup & resilience, and migration parity script.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import fitz
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.core.database import get_async_session_context
from app.core.security import hash_password, verify_password
from app.main import app
from app.models.base import AuditLog, SecurityEvent, User, utcnow
from app.services.extraction import StructuredExtractionService
from app.services.ocr_pipeline import process_document
from app.services.storage import StorageAuthenticationError, StorageService
from app.services.transactional_email import EmailSendResult

TAG = uuid.uuid4().hex[:8]


def _build_pdf(text: str) -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 100), text, fontsize=11)
    data = doc.tobytes()
    doc.close()
    return data


def _extract_scalar(extracted: dict, key: str):
    val = extracted.get("normalized_fields", {}).get(key)
    if isinstance(val, list) and val:
        return val[0].get("value")
    return val


def test_ocr_evaluation_benchmark_accuracy_and_confidence():
    """Reproducible OCR + StructuredExtraction evaluation suite across synthetic
    Indian patent grant certificate and design registration fixtures.
    """
    svc = StructuredExtractionService()
    cases = [
        {
            "name": "indian_patent_grant",
            "filename": "patent_eval.pdf",
            "ip_type": "PATENT",
            "text": (
                "INTELLECTUAL PROPERTY INDIA\n"
                "Patent No.: 512345\n"
                "Application Number: 202341012345\n"
                "Title of Invention: Adaptive Grid Voltage Controller\n"
                "Applicant: PSG Institute of Technology\n"
                "Inventor(s): Dr. Ramesh Kumar, Dr. Ananya Rao\n"
                "Date of Filing: 12/01/2023\n"
                "Publication Date: 20/07/2023\n"
                "Date of Grant: 18th March 2025\n"
            ),
            "expected": {
                "patent_number": "512345",
                "application_number": "202341012345",
                "filing_date": date(2023, 1, 12),
                "grant_date": date(2025, 3, 18),
            },
        },
        {
            "name": "indian_design_certificate",
            "filename": "design_eval.pdf",
            "ip_type": "DESIGN_REGISTRATION",
            "text": (
                "CERTIFICATE OF REGISTRATION OF DESIGN\n"
                "Design No. 412345-001\n"
                "Title: Wearable Posture Monitor\n"
                "Proprietor: Department of ECE\n"
                "Creator: Dr. Karthik Subramanian\n"
                "Date of Registration: 05/08/2024\n"
            ),
            "expected": {
                "design_number": "412345-001",
                "registration_date": date(2024, 8, 5),
            },
        },
    ]

    metrics = []
    for case in cases:
        pdf_bytes = _build_pdf(case["text"])
        doc_res = process_document(pdf_bytes, filename=case["filename"])
        assert doc_res.success is True
        assert doc_res.ocr.confidence > 0.5
        ext = svc.extract_from_text(doc_res.ocr.text, ip_type=case["ip_type"])
        hits = 0
        for field, expected_val in case["expected"].items():
            actual = _extract_scalar(ext, field)
            assert actual == expected_val, f"{case['name']} {field}: got {actual!r}, expected {expected_val!r}"
            hits += 1
        metrics.append({"case": case["name"], "accuracy": hits / len(case["expected"]), "ocr_conf": doc_res.ocr.confidence})

    assert all(m["accuracy"] == 1.0 for m in metrics)


def test_password_reset_token_lifecycle_single_use_and_expiry(monkeypatch):
    """End-to-end forgot-password -> verify-otp -> reset-password lifecycle using
    mocked Resend email transport (no external emails sent), testing expiry,
    tampering, and single-use invalidation.
    """
    from app.api import auth as auth_mod
    from app.models.base import PasswordResetOtp

    uid = f"rst-u-{TAG}"
    email = f"rst.{TAG}@faculty.edu"
    captured_otps: list[str] = []

    async def _fake_resend(to_email: str, otp: str, user_name: str = "", idempotency_key: str | None = None) -> EmailSendResult:
        captured_otps.append(otp)
        return EmailSendResult(provider="resend", status="ACCEPTED", accepted=True, http_status=200, reason="mocked-ok")

    async def _setup():
        async with get_async_session_context() as db:
            db.add(User(
                id=uid, email=email, official_email=email, full_name="Reset User",
                password_hash=hash_password("OldSecret!123"), role="faculty",
                faculty_id=uid, is_active=True, status="active",
            ))
            await db.commit()

    async def _teardown():
        async with get_async_session_context() as db:
            await db.execute(delete(AuditLog).where(AuditLog.target_id == uid))
            await db.execute(delete(PasswordResetOtp).where(PasswordResetOtp.user_id == uid))
            await db.execute(delete(User).where(User.id == uid))
            await db.commit()

    monkeypatch.setattr(auth_mod, "active_password_reset_provider", lambda: "resend")
    monkeypatch.setattr(auth_mod, "send_reset_otp_via_resend", _fake_resend)

    asyncio.run(_setup())
    try:
        with TestClient(app) as client:
            r_forgot = client.post("/api/v1/auth/forgot-password", json={"email": email})
            assert r_forgot.status_code == 200, r_forgot.text
            assert len(captured_otps) == 1
            raw_otp = captured_otps[0]
            assert len(raw_otp) == 6 and raw_otp.isdigit()

            # 1. Wrong OTP rejected
            r_bad = client.post(
                "/api/v1/auth/verify-otp",
                json={"email": email, "otp": "000000" if raw_otp != "000000" else "999999"},
            )
            assert r_bad.status_code in (400, 401), r_bad.text

            # 2. Valid OTP verifies once and resets password
            r_ver = client.post("/api/v1/auth/verify-otp", json={"email": email, "otp": raw_otp})
            assert r_ver.status_code == 200, r_ver.text
            reset_token = r_ver.json()["reset_token"]

            r_ok = client.post(
                "/api/v1/auth/reset-password",
                json={"email": email, "reset_token": reset_token, "new_password": "NewSecret!456"},
            )
            assert r_ok.status_code == 200, r_ok.text

            # 3. Replay of same OTP / reset_token rejected
            r_replay = client.post(
                "/api/v1/auth/reset-password",
                json={"email": email, "reset_token": reset_token, "new_password": "AnotherSecret!789"},
            )
            assert r_replay.status_code in (400, 401), r_replay.text

        async def _verify_pwd_updated_and_test_expired():
            async with get_async_session_context() as db:
                user = (await db.execute(select(User).where(User.id == uid))).scalar_one()
                assert verify_password("NewSecret!456", user.password_hash) is True
                now = utcnow()
                db.add(PasswordResetOtp(
                    id=f"exp-{TAG}",
                    user_id=uid,
                    email=email,
                    otp_hash=hash_password("123456"),
                    attempts=0,
                    max_attempts=5,
                    expires_at=now - timedelta(minutes=5),
                    cooldown_until=now - timedelta(minutes=4),
                    created_at=now - timedelta(minutes=10),
                ))
                await db.commit()

        asyncio.run(_verify_pwd_updated_and_test_expired())
        with TestClient(app) as client:
            r_exp = client.post(
                "/api/v1/auth/reset-password",
                json={"email": email, "otp": "123456", "new_password": "ExpiredTry!999"},
            )
            assert r_exp.status_code in (400, 401), r_exp.text
    finally:
        asyncio.run(_teardown())


def test_storage_service_traversal_and_remote_failure_cleanup(tmp_path: Path, monkeypatch):
    """StorageService rejects path traversal and removes temporary local files
    cleanly if remote backend sync fails.
    """
    from app.core import config as app_config

    monkeypatch.setattr(app_config.upload_settings, "local_storage_root", str(tmp_path))
    monkeypatch.setattr(app_config.upload_settings, "storage_backend", "gdrive")
    svc = StorageService()

    try:
        svc.save_file("../escape.pdf", b"%PDF-1.4")
        assert False, "Expected ValueError for path traversal"
    except ValueError:
        pass
    assert svc.get_file_path("../../etc/passwd") is None

    with patch.object(type(svc.gdrive), "is_configured", new=True), patch.object(
        svc.gdrive, "upload_file", side_effect=RuntimeError("drive quota exceeded")
    ):
        try:
            svc.save_file("records/fail_probe.pdf", b"%PDF-1.4 fail", original_name="fail.pdf")
            assert False, "Expected remote failure to raise"
        except RuntimeError:
            pass
    assert not (tmp_path / "records/fail_probe.pdf").exists()


def test_migration_parity_script_passes_on_isolated_test_db():
    """Verify scripts/check_migration_parity.py matches Alembic head and schema."""
    import sys

    scripts_dir = Path(__file__).resolve().parents[2] / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import check_migration_parity

    report = check_migration_parity.inspect_migration_parity()
    assert report["parity_ok"] is True, json.dumps(report)
    assert report["missing_tables"] == []
    assert report["missing_columns"] == {}
    assert report["missing_indexes"] == []
    assert "013" in report["repo_heads"]
