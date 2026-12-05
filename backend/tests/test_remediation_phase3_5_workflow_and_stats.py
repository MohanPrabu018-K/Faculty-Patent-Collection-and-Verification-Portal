"""Phase 3 & Phase 5 remediation tests: encrypted/corrupt PDFs, GRANTED immutability,
PATCH date validation, HOD/co-inventor file download scoping, and department/overview
statistics reconciliation (including master_ip_id IS NULL and multi-department records).
"""
from __future__ import annotations

import asyncio
import uuid
from pathlib import Path

import fitz
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.core.config import app_settings, upload_settings
from app.core.database import get_async_session_context
from app.core.security import generate_jwt_token, hash_password
from app.main import app
from app.models.base import (
    AssociationRequest,
    AuditLog,
    Department,
    IpContributor,
    IpFile,
    IpRecord,
    User,
)
from app.services.ocr_pipeline import _process_document_uncached
from app.services.search_analytics import AnalyticsService
from app.services.storage import get_storage_service, reset_storage_service

TAG = uuid.uuid4().hex[:8]


def _tok(sub: str, role: str = "faculty", dept: str = "") -> str:
    return generate_jwt_token(
        sub, app_settings.secret_key, app_settings.jwt_algorithm,
        minutes=30, email=f"{sub}@example.test", role=role,
        faculty_id=sub, department_id=dept, full_name=sub,
    )


def _h(client: TestClient, token: str) -> dict[str, str]:
    client.cookies.set("csrf_token", "t")
    return {"Authorization": f"Bearer {token}", "X-CSRF-Token": "t"}


def test_encrypted_and_corrupt_pdfs_fail_safely_without_exceptions():
    """Password-protected PDFs and corrupt PDF bytes return clean failed
    DocumentProcessingResult with descriptive warnings and no crashes.
    """
    doc = fitz.open()
    p = doc.new_page()
    p.insert_text((72, 120), "Encrypted Secret Patent 202541000001")
    encrypted_bytes = doc.tobytes(
        encryption=fitz.PDF_ENCRYPT_AES_256,
        owner_pw="owner-secret",
        user_pw="user-secret",
    )
    doc.close()

    res_enc = _process_document_uncached(encrypted_bytes, filename="encrypted.pdf")
    assert res_enc.success is False
    assert any("password-protected" in w.lower() for w in res_enc.warnings), res_enc.warnings

    res_corrupt = _process_document_uncached(b"%PDF-1.4\n%%EOF\nCORRUPT-DATA", filename="corrupt.pdf")
    assert res_corrupt.success is False
    assert len(res_corrupt.warnings) >= 1

    res_empty = _process_document_uncached(b"", filename="empty.pdf")
    assert res_empty.success is False


def test_granted_immutability_patch_date_parsing_and_file_download_scoping():
    """Verify:
    - GRANTED record rejects PATCH /ip-records/{id} and POST /faculty/{id}/review with 409.
    - Editable record PATCH validates & parses ISO / DD/MM/YYYY dates cleanly and rejects invalid dates with 422.
    - HOD of represented collaborator department + accepted co-inventor can download file (200),
      while same-dept HOD is denied file download for pre-stage records (403).
    """
    dept_a = f"p3-da-{TAG}"
    dept_b = f"p3-db-{TAG}"
    up_id = f"p3-up-{TAG}"
    coinv_id = f"p3-ci-{TAG}"
    hod_a = f"p3-ha-{TAG}"
    hod_b = f"p3-hb-{TAG}"
    granted_id = f"p3-gr-{TAG}"
    pre_id = f"p3-pre-{TAG}"
    storage_key_gr = f"remediation_probe_gr_{TAG}.pdf"
    storage_key_pre = f"remediation_probe_pre_{TAG}.pdf"

    reset_storage_service()
    storage = get_storage_service()
    saved_bytes = b"%PDF-1.4 remediation download probe\n%%EOF"
    storage.save_file(storage_key_gr, saved_bytes, content_type="application/pdf", original_name="probe.pdf")
    storage.save_file(storage_key_pre, saved_bytes, content_type="application/pdf", original_name="probe.pdf")

    async def _setup():
        async with get_async_session_context() as db:
            db.add(Department(id=dept_a, name=f"P3 Dept A {TAG}", code=f"P3A{TAG}", is_active=True))
            db.add(Department(id=dept_b, name=f"P3 Dept B {TAG}", code=f"P3B{TAG}", is_active=True))
            await db.flush()
            for uid, role, dept in (
                (up_id, "faculty", dept_a),
                (coinv_id, "faculty", dept_b),
                (hod_a, "hod_admin", dept_a),
                (hod_b, "hod_admin", dept_b),
            ):
                db.add(User(
                    id=uid, email=f"{uid}@example.test", full_name=uid,
                    password_hash=hash_password("secret123"), role=role,
                    faculty_id=uid, department_id=dept, is_active=True, status="active",
                ))
            db.add(IpRecord(
                id=granted_id, ip_type="PATENT", patent_number=f"P3-PAT-{TAG}",
                title="Granted Multi-Dept Probe", verification_status="VERIFIED",
                processing_status="COMPLETED", workflow_state="GRANTED",
                uploader_id=up_id, department_id=dept_a,
            ))
            db.add(IpRecord(
                id=pre_id, ip_type="PATENT", patent_number=f"P3-PRE-{TAG}",
                title="Pre-Stage Editable Probe", verification_status="VERIFICATION_REQUIRED",
                processing_status="COMPLETED", workflow_state="FACULTY_ASSOCIATION_PENDING",
                uploader_id=up_id, department_id=dept_a,
            ))
            db.add(IpContributor(
                id=f"p3-c-{TAG}", ip_record_id=granted_id, user_id=coinv_id,
                name="Co Inventor B", contributor_type="INTERNAL_FACULTY",
                is_external=False, department=dept_b, match_status="CONFIRMED_INTERNAL",
            ))
            db.add(AssociationRequest(
                id=f"p3-ar-{TAG}", ip_record_id=granted_id,
                requesting_faculty_id=up_id, requester_id=up_id,
                target_faculty_id=coinv_id, recipient_id=coinv_id,
                status="ACCEPTED",
            ))
            for idx, (rid, skey) in enumerate(((granted_id, storage_key_gr), (pre_id, storage_key_pre)), 1):
                db.add(IpFile(
                    id=f"p3-f{idx}-{TAG}", ip_record_id=rid, uploaded_by=up_id,
                    storage_key=skey, original_filename="probe.pdf",
                    file_extension=".pdf", file_size_bytes=len(saved_bytes),
                    mime_type="application/pdf", upload_status="COMPLETED",
                ))
            await db.commit()

    async def _teardown():
        async with get_async_session_context() as db:
            uids = [up_id, coinv_id, hod_a, hod_b]
            rids = [granted_id, pre_id]
            await db.execute(delete(AuditLog).where(AuditLog.target_id.in_(rids) | AuditLog.actor_id.in_(uids)))
            await db.execute(delete(AssociationRequest).where(AssociationRequest.ip_record_id.in_(rids)))
            await db.execute(delete(IpContributor).where(IpContributor.ip_record_id.in_(rids)))
            await db.execute(delete(IpFile).where(IpFile.ip_record_id.in_(rids)))
            await db.execute(delete(IpRecord).where(IpRecord.id.in_(rids)))
            await db.execute(delete(User).where(User.id.in_(uids)))
            await db.execute(delete(Department).where(Department.id.in_([dept_a, dept_b])))
            await db.commit()

    asyncio.run(_setup())
    try:
        with TestClient(app) as client:
            up_hdrs = _h(client, _tok(up_id, "faculty", dept_a))
            # 1. Granted record cannot be mutated
            r_patch_gr = client.patch(f"/api/v1/ip-records/{granted_id}", json={"title": "Tampered"}, headers=up_hdrs)
            assert r_patch_gr.status_code == 409, r_patch_gr.text
            assert r_patch_gr.json().get("error") == "RECORD_TERMINAL"

            r_rev_gr = client.post(
                f"/api/v1/faculty/{granted_id}/review",
                json={"corrections": {"title": "Tampered"}},
                headers=up_hdrs,
            )
            assert r_rev_gr.status_code == 409, r_rev_gr.text
            assert r_rev_gr.json().get("error") == "RECORD_TERMINAL"

            # 2. Editable record PATCH parses dates and rejects bad dates
            r_bad_date = client.patch(
                f"/api/v1/ip-records/{pre_id}",
                json={"grant_date": "not-a-valid-date"},
                headers=up_hdrs,
            )
            assert r_bad_date.status_code == 422, r_bad_date.text

            r_good_date = client.patch(
                f"/api/v1/ip-records/{pre_id}",
                json={"filing_date": "15/03/2024", "grant_date": "2024-10-22"},
                headers=up_hdrs,
            )
            assert r_good_date.status_code == 200, r_good_date.text

            # 3. File download: accepted co-inventor (200) and represented collaborator HOD B (200)
            r_dl_ci = client.get(f"/api/v1/ip-records/{granted_id}/file", headers=_h(client, _tok(coinv_id, "faculty", dept_b)))
            assert r_dl_ci.status_code == 200, r_dl_ci.text
            assert r_dl_ci.content == saved_bytes

            r_dl_hb = client.get(f"/api/v1/ip-records/{granted_id}/file", headers=_h(client, _tok(hod_b, "hod_admin", dept_b)))
            assert r_dl_hb.status_code == 200, r_dl_hb.text

            # Pre-stage record must not leak to same-dept HOD on file download
            r_dl_pre_ha = client.get(f"/api/v1/ip-records/{pre_id}/file", headers=_h(client, _tok(hod_a, "hod_admin", dept_a)))
            assert r_dl_pre_ha.status_code == 403, r_dl_pre_ha.text
    finally:
        storage.delete_file(storage_key_gr)
        storage.delete_file(storage_key_pre)
        asyncio.run(_teardown())


def test_department_statistics_and_overview_reconcile():
    """Reconciles AnalyticsService (records without master_ip_id are counted) and
    HOD dashboard/documents/reports (represented depts included, pre-stage excluded).
    """
    dept_x = f"p5-dx-{TAG}"
    dept_y = f"p5-dy-{TAG}"
    up_x = f"p5-ux-{TAG}"
    ci_y = f"p5-ciy-{TAG}"
    hod_x = f"p5-hx-{TAG}"
    hod_y = f"p5-hy-{TAG}"
    rec_post = f"p5-post-{TAG}"
    rec_pre = f"p5-pre-{TAG}"

    async def _setup():
        async with get_async_session_context() as db:
            db.add(Department(id=dept_x, name=f"P5 Dept X {TAG}", code=f"P5X{TAG}", is_active=True))
            db.add(Department(id=dept_y, name=f"P5 Dept Y {TAG}", code=f"P5Y{TAG}", is_active=True))
            await db.flush()
            for uid, role, dept in (
                (up_x, "faculty", dept_x),
                (ci_y, "faculty", dept_y),
                (hod_x, "hod_admin", dept_x),
                (hod_y, "hod_admin", dept_y),
            ):
                db.add(User(
                    id=uid, email=f"{uid}@example.test", full_name=uid,
                    password_hash=hash_password("secret123"), role=role,
                    faculty_id=uid, department_id=dept, is_active=True, status="active",
                ))
            # Post-stage collaborative patent with master_ip_id=None
            db.add(IpRecord(
                id=rec_post, ip_type="PATENT", patent_number=f"P5-POST-{TAG}",
                title="Reconciliation Collab Patent", master_ip_id=None,
                verification_status="VERIFIED", processing_status="COMPLETED",
                workflow_state="FACULTY_ASSOCIATION_COMPLETE",
                uploader_id=up_x, department_id=dept_x,
            ))
            # Pre-stage record in dept_x (must NOT count in HOD totals)
            db.add(IpRecord(
                id=rec_pre, ip_type="PATENT", patent_number=f"P5-PRE-{TAG}",
                title="Reconciliation Pre-Stage Patent", master_ip_id=None,
                verification_status="VERIFICATION_REQUIRED", processing_status="COMPLETED",
                workflow_state="FACULTY_ASSOCIATION_PENDING",
                uploader_id=up_x, department_id=dept_x,
            ))
            db.add(IpContributor(
                id=f"p5-c-{TAG}", ip_record_id=rec_post, user_id=ci_y,
                name="P5 CoInv Y", contributor_type="INTERNAL_FACULTY",
                is_external=False, department=dept_y, match_status="CONFIRMED_INTERNAL",
            ))
            await db.commit()

    async def _teardown():
        async with get_async_session_context() as db:
            uids = [up_x, ci_y, hod_x, hod_y]
            rids = [rec_post, rec_pre]
            await db.execute(delete(IpContributor).where(IpContributor.ip_record_id.in_(rids)))
            await db.execute(delete(IpRecord).where(IpRecord.id.in_(rids)))
            await db.execute(delete(User).where(User.id.in_(uids)))
            await db.execute(delete(Department).where(Department.id.in_([dept_x, dept_y])))
            await db.commit()

    asyncio.run(_setup())
    try:
        async def _check_analytics():
            svc = AnalyticsService()
            depts, _ = await svc.get_by_department(department_id=dept_x)
            assert len(depts) == 1
            # Previously 0 when master_ip_id was None; now must include both records in dept_x
            assert depts[0].total_records == 2, depts[0]
            assert depts[0].verified_records == 1, depts[0]

        asyncio.run(_check_analytics())

        with TestClient(app) as client:
            for hid, did in ((hod_x, dept_x), (hod_y, dept_y)):
                hdrs = _h(client, _tok(hid, "hod_admin", did))
                dash = client.get("/api/v1/hod/dashboard", headers=hdrs).json()
                docs = client.get("/api/v1/hod/documents", headers=hdrs).json()
                reps = client.get("/api/v1/hod/reports", headers=hdrs).json()
                assert dash["kpis"]["requires_approval"] == 0
                assert dash["kpis"]["total_documents"] == 1
                assert docs["total"] == 1
                assert reps["summary"]["total_documents"] == 1
                assert docs["documents"][0]["id"] == rec_post
    finally:
        asyncio.run(_teardown())
