"""Release-gate regression tests covering BUG-01 through BUG-07 against test_fpp.

Every test creates isolated throwaway records with a unique run prefix and
deletes every created row and file in ``finally``. Never modifies shared demo rows.
"""
from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.core.config import app_settings
from app.core.database import get_async_session_context
from app.core.security import generate_jwt_token, hash_password
from app.main import app
from app.models.base import (
    AssociationRequest,
    AuditLog,
    ConflictCase,
    Department,
    Designation,
    DuplicateCase,
    IpContributor,
    IpFile,
    IpRecord,
    MasterIpRecord,
    Notification,
    User,
    VerificationAttempt,
)
from app.services.search_analytics import AnalyticsService
from app.services.storage import get_storage_service

TAG = uuid.uuid4().hex[:8]


@pytest.fixture(autouse=True)
def _reset_rate_limiters():
    from app.api.deps import rate_limit_state
    from app.core.security_middleware import _rate_limiter

    rate_limit_state.counts.clear()
    if hasattr(_rate_limiter, "_buckets"):
        _rate_limiter._buckets.clear()
    yield
    rate_limit_state.counts.clear()
    if hasattr(_rate_limiter, "_buckets"):
        _rate_limiter._buckets.clear()


def _tok(sub: str, role: str = "faculty", dept: str | None = None) -> str:
    return generate_jwt_token(
        sub,
        app_settings.secret_key,
        app_settings.jwt_algorithm,
        minutes=30,
        email=f"{sub}@example.test",
        role=role,
        faculty_id=sub,
        department_id=dept or "",
        full_name=sub,
    )


def _h(client: TestClient, token: str) -> dict[str, str]:
    client.cookies.set("csrf_token", "t")
    return {"Authorization": f"Bearer {token}", "X-CSRF-Token": "t"}


def test_bug01_granted_patent_immutability_and_legitimate_non_granted_updates():
    """BUG-01: PATCH /api/v1/admin/ip-records/{id} rejects all mutations on GRANTED
    records with deterministic 409 RECORD_TERMINAL without modifying DB or writing
    audit logs, while preserving legitimate non-granted updates.
    """
    dept_a = f"rg1-da-{TAG}"
    dept_b = f"rg1-db-{TAG}"
    desg_id = f"rg1-dsg-{TAG}"
    up_id = f"rg1-up-{TAG}"
    adm_id = f"rg1-adm-{TAG}"
    gr_id = f"rg1-gr-{TAG}"
    ng_id = f"rg1-ng-{TAG}"

    async def _setup():
        async with get_async_session_context() as db:
            db.add(Department(id=dept_a, name=f"RG1 Dept A {TAG}", code=f"R1A{TAG}", is_active=True))
            db.add(Department(id=dept_b, name=f"RG1 Dept B {TAG}", code=f"R1B{TAG}", is_active=True))
            db.add(Designation(id=desg_id, name=f"RG1 Prof {TAG}", title=f"RG1 Prof {TAG}", is_active=True))
            await db.flush()
            db.add(User(
                id=up_id, email=f"{up_id}@example.test", full_name="RG1 Up",
                password_hash=hash_password("secret123"), role="faculty",
                faculty_id=up_id, department_id=dept_a, is_active=True, status="active",
            ))
            db.add(User(
                id=adm_id, email=f"{adm_id}@example.test", full_name="RG1 Adm",
                password_hash=hash_password("secret123"), role="super_admin",
                faculty_id=adm_id, is_active=True, status="active",
            ))
            db.add(IpRecord(
                id=gr_id, ip_type="PATENT", patent_number=f"RG1-GR-{TAG}",
                title="Immutable Granted Patent",
                verification_status="VERIFIED", processing_status="COMPLETED",
                workflow_state="GRANTED", uploader_id=up_id, department_id=dept_a,
                is_archived=False,
            ))
            db.add(IpRecord(
                id=ng_id, ip_type="PATENT", patent_number=f"RG1-NG-{TAG}",
                title="Mutable Non-Granted Patent",
                verification_status="VERIFICATION_REQUIRED", processing_status="COMPLETED",
                workflow_state="VERIFIED", uploader_id=up_id, department_id=dept_a,
                is_archived=False,
            ))
            await db.commit()

    async def _teardown():
        async with get_async_session_context() as db:
            await db.execute(delete(AuditLog).where(AuditLog.target_id.in_([gr_id, ng_id])))
            await db.execute(delete(AuditLog).where(AuditLog.actor_id == adm_id))
            await db.execute(delete(IpRecord).where(IpRecord.id.in_([gr_id, ng_id])))
            await db.execute(delete(User).where(User.id.in_([up_id, adm_id])))
            await db.execute(delete(Designation).where(Designation.id == desg_id))
            await db.execute(delete(Department).where(Department.id.in_([dept_a, dept_b])))
            await db.commit()

    asyncio.run(_setup())
    try:
        payloads = [
            {"title": "Tampered Title"},
            {"verification_status": "UNVERIFIED"},
            {"processing_status": "PENDING"},
            {"department_id": dept_b},
            {"designation_id": desg_id},
            {"is_archived": True},
            {
                "title": "Combined Tamper",
                "verification_status": "MISMATCH",
                "processing_status": "FAILED",
                "department_id": dept_b,
                "designation_id": desg_id,
                "is_archived": True,
            },
        ]
        with TestClient(app) as client:
            hdrs = _h(client, _tok(adm_id, role="super_admin"))
            for body in payloads:
                r = client.patch(f"/api/v1/admin/ip-records/{gr_id}", json=body, headers=hdrs)
                assert r.status_code == 409, f"{body} -> {r.status_code} {r.text}"
                assert r.json().get("error") == "RECORD_TERMINAL"

            r_ok = client.patch(
                f"/api/v1/admin/ip-records/{ng_id}",
                json={"title": "Updated Non-Granted Title", "designation_id": desg_id},
                headers=hdrs,
            )
            assert r_ok.status_code == 200, r_ok.text

        async def _verify_db():
            async with get_async_session_context() as db:
                gr = (await db.execute(select(IpRecord).where(IpRecord.id == gr_id))).scalar_one()
                assert gr.title == "Immutable Granted Patent"
                assert gr.verification_status == "VERIFIED"
                assert gr.processing_status == "COMPLETED"
                assert gr.department_id == dept_a
                assert gr.designation_id is None
                assert gr.is_archived is False
                gr_audits = (await db.execute(
                    select(AuditLog).where(AuditLog.target_id == gr_id)
                )).scalars().all()
                assert gr_audits == []

                ng = (await db.execute(select(IpRecord).where(IpRecord.id == ng_id))).scalar_one()
                assert ng.title == "Updated Non-Granted Title"
                assert ng.designation_id == desg_id
                ng_audits = (await db.execute(
                    select(AuditLog).where(AuditLog.target_id == ng_id)
                )).scalars().all()
                assert [a.action for a in ng_audits] == ["IP_RECORD_UPDATED"]

        asyncio.run(_verify_db())
    finally:
        asyncio.run(_teardown())


def test_bug02_hod_is_strictly_read_only_and_get_endpoints_work():
    """BUG-02: HOD cannot call POST /api/v1/hod/reminders or any verification/association
    mutation; zero reminder audit logs written; legitimate HOD GET endpoints still 200.
    """
    dept_id = f"rg2-d-{TAG}"
    hod_id = f"rg2-hod-{TAG}"
    fac_id = f"rg2-fac-{TAG}"
    rec_id = f"rg2-rec-{TAG}"
    att_id = f"rg2-att-{TAG}"

    async def _setup():
        async with get_async_session_context() as db:
            db.add(Department(id=dept_id, name=f"RG2 Dept {TAG}", code=f"R2{TAG}", is_active=True))
            await db.flush()
            db.add(User(
                id=hod_id, email=f"{hod_id}@example.test", full_name="RG2 HOD",
                password_hash=hash_password("secret123"), role="hod_admin",
                faculty_id=hod_id, department_id=dept_id, is_active=True, status="active",
            ))
            db.add(User(
                id=fac_id, email=f"{fac_id}@example.test", full_name="RG2 Fac",
                password_hash=hash_password("secret123"), role="faculty",
                faculty_id=fac_id, department_id=dept_id, is_active=True, status="active",
            ))
            db.add(IpRecord(
                id=rec_id, ip_type="PATENT", patent_number=f"RG2-PAT-{TAG}",
                title="HOD Read-Only Probe", verification_status="VERIFIED",
                processing_status="COMPLETED", workflow_state="FACULTY_ASSOCIATION_COMPLETE",
                uploader_id=fac_id, department_id=dept_id,
            ))
            db.add(VerificationAttempt(
                id=att_id, ip_record_id=rec_id, source="google_patents",
                attempt_number=1, status="VERIFICATION_REQUIRED",
            ))
            await db.commit()

    async def _teardown():
        async with get_async_session_context() as db:
            await db.execute(delete(AuditLog).where(AuditLog.actor_id == hod_id))
            await db.execute(delete(AuditLog).where(AuditLog.target_id.in_([rec_id, dept_id])))
            await db.execute(delete(VerificationAttempt).where(VerificationAttempt.id == att_id))
            await db.execute(delete(IpRecord).where(IpRecord.id == rec_id))
            await db.execute(delete(User).where(User.id.in_([hod_id, fac_id])))
            await db.execute(delete(Department).where(Department.id == dept_id))
            await db.commit()

    asyncio.run(_setup())
    try:
        with TestClient(app) as client:
            hdrs = _h(client, _tok(hod_id, role="hod_admin", dept=dept_id))

            r_rem = client.post("/api/v1/hod/reminders", json={"kind": "pending_documents"}, headers=hdrs)
            assert r_rem.status_code == 403, r_rem.text

            # Additional HOD mutation checks
            assert client.post(
                "/api/v1/verification/verify?ip_type=PATENT&identifier=IN2024001",
                headers=hdrs,
            ).status_code == 403
            assert client.post(
                f"/api/v1/verification/initiate/{rec_id}",
                json={"ip_type": "PATENT", "identifier": f"RG2-PAT-{TAG}"},
                headers=hdrs,
            ).status_code == 403
            assert client.post(f"/api/v1/verification/attempts/{att_id}/retry", headers=hdrs).status_code == 403
            assert client.post(f"/api/v1/faculty/{rec_id}/request-verification", headers=hdrs).status_code == 403

            # Legitimate HOD GET endpoints remain operational
            for ep in (
                "/api/v1/hod/dashboard",
                "/api/v1/hod/faculty",
                "/api/v1/hod/documents",
                "/api/v1/hod/reports",
                "/api/v1/hod/audit",
                "/api/v1/duplicates/",
                "/api/v1/conflicts/",
            ):
                rg = client.get(ep, headers=hdrs)
                assert rg.status_code == 200, f"{ep} -> {rg.status_code} {rg.text}"

        async def _verify_no_audit():
            async with get_async_session_context() as db:
                audits = (await db.execute(
                    select(AuditLog).where(
                        AuditLog.actor_id == hod_id,
                        AuditLog.action == "HOD_REMINDER_CREATED",
                    )
                )).scalars().all()
                assert audits == []

        asyncio.run(_verify_no_audit())
    finally:
        asyncio.run(_teardown())


def test_bug03_granted_record_blocks_associations_and_verification_mutations():
    """BUG-03 & Phase 3 #6: GRANTED records reject new association requests and
    verification initiation/retry mutations with 409 RECORD_TERMINAL without
    creating partial rows or notifications, while preserving existing history
    and non-granted associations.
    """
    up_id = f"rg3-up-{TAG}"
    peer_id = f"rg3-p-{TAG}"
    adm_id = f"rg3-adm-{TAG}"
    gr_id = f"rg3-gr-{TAG}"
    ng_id = f"rg3-ng-{TAG}"
    hist_assoc_id = f"rg3-ha-{TAG}"
    att_id = f"rg3-att-{TAG}"

    async def _setup():
        async with get_async_session_context() as db:
            for uid, role in ((up_id, "faculty"), (peer_id, "faculty"), (adm_id, "super_admin")):
                db.add(User(
                    id=uid, email=f"{uid}@example.test", full_name=uid,
                    password_hash=hash_password("secret123"), role=role,
                    faculty_id=uid, is_active=True, status="active",
                ))
            db.add(IpRecord(
                id=gr_id, ip_type="PATENT", patent_number=f"RG3-GR-{TAG}",
                title="Granted Terminal Association Probe",
                verification_status="VERIFIED", processing_status="COMPLETED",
                workflow_state="GRANTED", uploader_id=up_id,
            ))
            db.add(IpRecord(
                id=ng_id, ip_type="PATENT", patent_number=f"RG3-NG-{TAG}",
                title="Non-Granted Association Probe",
                verification_status="VERIFICATION_REQUIRED", processing_status="COMPLETED",
                workflow_state="FACULTY_ASSOCIATION_PENDING", uploader_id=up_id,
            ))
            await db.flush()
            db.add(AssociationRequest(
                id=hist_assoc_id, ip_record_id=gr_id,
                requesting_faculty_id=up_id, target_faculty_id=peer_id,
                requester_id=up_id, recipient_id=peer_id,
                status="ACCEPTED",
            ))
            db.add(VerificationAttempt(
                id=att_id, ip_record_id=gr_id, source="google_patents",
                attempt_number=1, status="VERIFIED",
            ))
            await db.commit()

    async def _teardown():
        async with get_async_session_context() as db:
            uids = [up_id, peer_id, adm_id]
            await db.execute(delete(Notification).where(Notification.user_id.in_(uids)))
            await db.execute(delete(AuditLog).where(AuditLog.actor_id.in_(uids)))
            await db.execute(delete(VerificationAttempt).where(VerificationAttempt.ip_record_id.in_([gr_id, ng_id])))
            await db.execute(delete(AssociationRequest).where(AssociationRequest.ip_record_id.in_([gr_id, ng_id])))
            await db.execute(delete(IpRecord).where(IpRecord.id.in_([gr_id, ng_id])))
            await db.execute(delete(User).where(User.id.in_(uids)))
            await db.commit()

    asyncio.run(_setup())
    try:
        with TestClient(app) as client:
            up_hdrs = _h(client, _tok(up_id, role="faculty"))
            adm_hdrs = _h(client, _tok(adm_id, role="super_admin"))

            for method, url, kwargs in (
                ("POST", "/api/v1/associations/", {"params": {"recipient_faculty_id": peer_id}, "json": {"record_id": gr_id}}),
                ("POST", "/api/v1/associations/send-all", {"json": {"record_id": gr_id}}),
                ("POST", f"/api/v1/faculty/{gr_id}/associate/{peer_id}", {}),
                ("POST", f"/api/v1/faculty/{gr_id}/request-verification", {}),
                ("POST", f"/api/v1/verification/initiate/{gr_id}", {"json": {"ip_type": "PATENT", "identifier": f"RG3-GR-{TAG}"}}),
                ("POST", f"/api/v1/verification/attempts/{att_id}/retry", {}),
            ):
                r = client.request(method, url, headers=up_hdrs if "verification/" not in url else adm_hdrs, **kwargs)
                assert r.status_code == 409, f"{url} -> {r.status_code} {r.text}"
                assert r.json().get("error") == "RECORD_TERMINAL"

            # Legitimate association on non-granted record succeeds
            r_ok = client.post(
                "/api/v1/associations/",
                params={"recipient_faculty_id": peer_id},
                json={"record_id": ng_id},
                headers=up_hdrs,
            )
            assert r_ok.status_code == 201, r_ok.text

        async def _verify_side_effects():
            async with get_async_session_context() as db:
                assocs = (await db.execute(
                    select(AssociationRequest).where(AssociationRequest.ip_record_id == gr_id)
                )).scalars().all()
                assert [a.id for a in assocs] == [hist_assoc_id]
                notifs = (await db.execute(
                    select(Notification).where(Notification.user_id == peer_id, Notification.related_entity_id != r_ok.json()["id"])
                )).scalars().all()
                assert notifs == []
                attempts = (await db.execute(
                    select(VerificationAttempt).where(VerificationAttempt.ip_record_id == gr_id)
                )).scalars().all()
                assert [a.id for a in attempts] == [att_id]

        asyncio.run(_verify_side_effects())
    finally:
        asyncio.run(_teardown())


def test_bug04_hod_download_follows_canonical_visibility_rules():
    """BUG-04: HOD raw file downloads enforce canonical workflow + department
    representation rules across same-dept, multi-dept contributor, pre-completion,
    processing, needs-review, granted, and unauthorized departments.
    """
    dept_a = f"rg4-da-{TAG}"
    dept_b = f"rg4-db-{TAG}"
    dept_c = f"rg4-dc-{TAG}"
    up_a = f"rg4-upa-{TAG}"
    co_b = f"rg4-cob-{TAG}"
    hod_a = f"rg4-hoda-{TAG}"
    hod_b = f"rg4-hodb-{TAG}"
    hod_c = f"rg4-hodc-{TAG}"
    rec_granted = f"rg4-gr-{TAG}"
    rec_collab = f"rg4-col-{TAG}"
    rec_pre = f"rg4-pre-{TAG}"
    rec_proc = f"rg4-proc-{TAG}"
    rec_review = f"rg4-rev-{TAG}"
    all_recs = [rec_granted, rec_collab, rec_pre, rec_proc, rec_review]

    storage = get_storage_service()
    stored_keys: list[str] = []

    async def _setup():
        async with get_async_session_context() as db:
            for did, code in ((dept_a, f"4A{TAG}"), (dept_b, f"4B{TAG}"), (dept_c, f"4C{TAG}")):
                db.add(Department(id=did, name=f"RG4 {did}", code=code, is_active=True))
            await db.flush()
            for uid, role, dept in (
                (up_a, "faculty", dept_a),
                (co_b, "faculty", dept_b),
                (hod_a, "hod_admin", dept_a),
                (hod_b, "hod_admin", dept_b),
                (hod_c, "hod_admin", dept_c),
            ):
                db.add(User(
                    id=uid, email=f"{uid}@example.test", full_name=uid,
                    password_hash=hash_password("secret123"), role=role,
                    faculty_id=uid, department_id=dept, is_active=True, status="active",
                ))
            specs = [
                (rec_granted, "GRANTED", "COMPLETED"),
                (rec_collab, "FACULTY_ASSOCIATION_COMPLETE", "COMPLETED"),
                (rec_pre, "FACULTY_ASSOCIATION_PENDING", "COMPLETED"),
                (rec_proc, "PROCESSING", "PROCESSING"),
                (rec_review, "NEEDS_REVIEW", "AWAITING_REVIEW"),
            ]
            for rid, wf, proc in specs:
                db.add(IpRecord(
                    id=rid, ip_type="PATENT", patent_number=f"RG4-{rid}",
                    title=f"RG4 {wf}", verification_status="VERIFIED" if wf == "GRANTED" else "VERIFICATION_REQUIRED",
                    processing_status=proc, workflow_state=wf,
                    uploader_id=up_a, department_id=dept_a,
                ))
            await db.flush()
            # Multi-department internal contributor on rec_collab, plus external contributor claiming dept_c
            db.add(IpContributor(
                id=f"rg4-cb-{TAG}", ip_record_id=rec_collab, user_id=co_b,
                name="Internal B", contributor_type="INTERNAL_FACULTY",
                is_external=False, department=dept_b, match_status="CONFIRMED_INTERNAL",
            ))
            db.add(IpContributor(
                id=f"rg4-ext-{TAG}", ip_record_id=rec_collab, user_id=None,
                name="External C", contributor_type="EXTERNAL",
                is_external=True, department=dept_c, match_status="EXTERNAL",
            ))
            saved_bytes = b"%PDF-1.4 rg4-test\n%%EOF"
            for idx, (rid, _, _) in enumerate(specs):
                skey = f"rg4_{idx}_{TAG}.pdf"
                storage.save_file(
                    skey,
                    saved_bytes,
                    content_type="application/pdf",
                    original_name=skey,
                )
                stored_keys.append(skey)
                db.add(IpFile(
                    id=f"rg4-f-{idx}-{TAG}", ip_record_id=rid, uploaded_by=up_a,
                    storage_key=skey, original_filename=skey,
                    file_extension=".pdf", file_size_bytes=len(saved_bytes),
                    mime_type="application/pdf", upload_status="COMPLETED",
                ))
            await db.commit()

    async def _teardown():
        async with get_async_session_context() as db:
            uids = [up_a, co_b, hod_a, hod_b, hod_c]
            await db.execute(delete(AuditLog).where(AuditLog.actor_id.in_(uids)))
            await db.execute(delete(IpFile).where(IpFile.ip_record_id.in_(all_recs)))
            await db.execute(delete(IpContributor).where(IpContributor.ip_record_id.in_(all_recs)))
            await db.execute(delete(IpRecord).where(IpRecord.id.in_(all_recs)))
            await db.execute(delete(User).where(User.id.in_(uids)))
            await db.execute(delete(Department).where(Department.id.in_([dept_a, dept_b, dept_c])))
            await db.commit()

    asyncio.run(_setup())
    try:
        with TestClient(app) as client:
            ha = _h(client, _tok(hod_a, "hod_admin", dept_a))
            hb = _h(client, _tok(hod_b, "hod_admin", dept_b))
            hc = _h(client, _tok(hod_c, "hod_admin", dept_c))

            # Same dept GRANTED + FACULTY_ASSOCIATION_COMPLETE -> 200
            assert client.get(f"/api/v1/ip-records/{rec_granted}/file", headers=ha).status_code == 200
            assert client.get(f"/api/v1/ip-records/{rec_collab}/file", headers=ha).status_code == 200

            # Multi-department contributor -> HOD-B sees collab patent, NOT granted patent of dept-a only
            assert client.get(f"/api/v1/ip-records/{rec_collab}/file", headers=hb).status_code == 200
            assert client.get(f"/api/v1/ip-records/{rec_granted}/file", headers=hb).status_code == 403

            # Unauthorized dept & external contributor non-leakage -> 403
            assert client.get(f"/api/v1/ip-records/{rec_granted}/file", headers=hc).status_code == 403
            assert client.get(f"/api/v1/ip-records/{rec_collab}/file", headers=hc).status_code == 403

            # Pre-completion, processing, and needs-review -> 403 even for same dept HOD
            for rid in (rec_pre, rec_proc, rec_review):
                assert client.get(f"/api/v1/ip-records/{rid}/file", headers=ha).status_code == 403
    finally:
        for k in stored_keys:
            storage.delete_file(k)
        asyncio.run(_teardown())


def test_bug05_analytics_overview_and_department_counts_avoid_double_counting():
    """BUG-05: Linked duplicate child rows sharing a master_ip_id count once in overview
    counts while unlinked records, multi-dept internal contributors, and external exclusions
    are attributed cleanly without dropping records or double-counting.
    """
    dept_a = f"rg5-da-{TAG}"
    dept_b = f"rg5-db-{TAG}"
    up_a = f"rg5-upa-{TAG}"
    co_b = f"rg5-cob-{TAG}"
    master_id = f"rg5-m-{TAG}"
    r_link1 = f"rg5-l1-{TAG}"
    r_link2 = f"rg5-l2-{TAG}"
    r_unlink = f"rg5-un-{TAG}"

    async def _get_baseline():
        return await AnalyticsService().get_overview()

    before = asyncio.run(_get_baseline())

    async def _setup():
        async with get_async_session_context() as db:
            db.add(Department(id=dept_a, name=f"RG5 Dept A {TAG}", code=f"5A{TAG}", is_active=True))
            db.add(Department(id=dept_b, name=f"RG5 Dept B {TAG}", code=f"5B{TAG}", is_active=True))
            await db.flush()
            db.add(User(
                id=up_a, email=f"{up_a}@example.test", full_name="RG5 Up A",
                password_hash=hash_password("secret123"), role="faculty",
                faculty_id=up_a, department_id=dept_a, is_active=True, status="active",
            ))
            db.add(User(
                id=co_b, email=f"{co_b}@example.test", full_name="RG5 Co B",
                password_hash=hash_password("secret123"), role="faculty",
                faculty_id=co_b, department_id=dept_b, is_active=True, status="active",
            ))
            db.add(MasterIpRecord(
                id=master_id, ip_type="PATENT", patent_number=f"RG5-M-{TAG}",
                title="Linked Canonical Patent",
            ))
            await db.flush()
            # Two linked rows sharing master_id in dept_a (both pending verification & processing)
            for rid in (r_link1, r_link2):
                db.add(IpRecord(
                    id=rid, ip_type="PATENT", patent_number=f"RG5-M-{TAG}",
                    master_ip_id=master_id, title="Linked Canonical Patent",
                    verification_status="UNVERIFIED", processing_status="PENDING",
                    workflow_state="UPLOADED", uploader_id=up_a, department_id=dept_a,
                ))
            # Unlinked verified patent in dept_a with internal contributor in dept_b + external contributor
            db.add(IpRecord(
                id=r_unlink, ip_type="DESIGN_REGISTRATION", design_number=f"RG5-D-{TAG}",
                master_ip_id=None, title="Unlinked Design Patent",
                verification_status="VERIFIED", processing_status="COMPLETED",
                workflow_state="FACULTY_ASSOCIATION_COMPLETE", uploader_id=up_a, department_id=dept_a,
            ))
            await db.flush()
            db.add(IpContributor(
                id=f"rg5-c1-{TAG}", ip_record_id=r_unlink, user_id=co_b,
                name="RG5 Co B", contributor_type="INTERNAL_FACULTY",
                is_external=False, department=dept_b, match_status="CONFIRMED_INTERNAL",
            ))
            db.add(IpContributor(
                id=f"rg5-ce-{TAG}", ip_record_id=r_link1, user_id=co_b,
                name="RG5 Ext", contributor_type="EXTERNAL",
                is_external=True, department=dept_b, match_status="EXTERNAL",
            ))
            await db.commit()

    async def _teardown():
        async with get_async_session_context() as db:
            rids = [r_link1, r_link2, r_unlink]
            await db.execute(delete(IpContributor).where(IpContributor.ip_record_id.in_(rids)))
            await db.execute(delete(IpRecord).where(IpRecord.id.in_(rids)))
            await db.execute(delete(MasterIpRecord).where(MasterIpRecord.id == master_id))
            await db.execute(delete(User).where(User.id.in_([up_a, co_b])))
            await db.execute(delete(Department).where(Department.id.in_([dept_a, dept_b])))
            await db.commit()

    asyncio.run(_setup())
    try:
        async def _verify():
            svc = AnalyticsService()
            after = await svc.get_overview()
            # 1 linked canonical + 1 unlinked = +2 total (never +3)
            assert after.total_ip_records - before.total_ip_records == 2
            assert after.verified_records - before.verified_records == 1
            assert after.pending_verification - before.pending_verification == 1
            assert after.pending_processing - before.pending_processing == 1
            assert after.by_ip_type.get("PATENT", 0) - before.by_ip_type.get("PATENT", 0) == 1
            assert after.by_ip_type.get("DESIGN_REGISTRATION", 0) - before.by_ip_type.get("DESIGN_REGISTRATION", 0) == 1
            assert after.by_department.get(f"RG5 Dept A {TAG}") == 2
            # Dept B gets r_unlink via internal co-inventor ONLY; external contributor on r_link1 must NOT leak into Dept B
            assert after.by_department.get(f"RG5 Dept B {TAG}") == 1

            depts_a, total_a = await svc.get_by_department(department_id=dept_a)
            depts_b, _ = await svc.get_by_department(department_id=dept_b)
            assert total_a == 1
            assert depts_a[0].total_records == 2 and depts_a[0].verified_records == 1
            assert depts_b[0].total_records == 1 and depts_b[0].verified_records == 1

        asyncio.run(_verify())
    finally:
        asyncio.run(_teardown())


def test_bug06_and_bug07_search_export_duplicates_and_conflicts_parity():
    """BUG-06 & BUG-07: Search, suggestions, exports, duplicates, and conflicts all
    enforce identical faculty collaborator visibility and canonical HOD visibility,
    supporting multi-department contributors while blocking pre-completion and external leaks.
    """
    dept_a = f"rg6-da-{TAG}"
    dept_b = f"rg6-db-{TAG}"
    dept_c = f"rg6-dc-{TAG}"
    up_a = f"rg6-upa-{TAG}"
    co_b = f"rg6-cob-{TAG}"
    hod_a = f"rg6-ha-{TAG}"
    hod_b = f"rg6-hb-{TAG}"
    hod_c = f"rg6-hc-{TAG}"
    rec_post = f"rg6-post-{TAG}"
    rec_pre = f"rg6-pre-{TAG}"
    dup_post = f"rg6-dpost-{TAG}"
    dup_pre = f"rg6-dpre-{TAG}"
    conf_post = f"rg6-cpost-{TAG}"
    conf_pre = f"rg6-cpre-{TAG}"
    all_recs = [rec_post, rec_pre]

    async def _setup():
        async with get_async_session_context() as db:
            for did, code in ((dept_a, f"6A{TAG}"), (dept_b, f"6B{TAG}"), (dept_c, f"6C{TAG}")):
                db.add(Department(id=did, name=f"RG6 {did}", code=code, is_active=True))
            await db.flush()
            for uid, role, dept in (
                (up_a, "faculty", dept_a),
                (co_b, "faculty", dept_b),
                (hod_a, "hod_admin", dept_a),
                (hod_b, "hod_admin", dept_b),
                (hod_c, "hod_admin", dept_c),
            ):
                db.add(User(
                    id=uid, email=f"{uid}@example.test", full_name=uid,
                    password_hash=hash_password("secret123"), role=role,
                    faculty_id=uid, department_id=dept, is_active=True, status="active",
                ))
            db.add(IpRecord(
                id=rec_post, ip_type="PATENT", patent_number=f"RG6-POST-{TAG}",
                title=f"RG6 Collab Visible {TAG}",
                verification_status="VERIFIED", processing_status="COMPLETED",
                workflow_state="FACULTY_ASSOCIATION_COMPLETE",
                uploader_id=up_a, department_id=dept_a,
            ))
            db.add(IpRecord(
                id=rec_pre, ip_type="PATENT", patent_number=f"RG6-PRE-{TAG}",
                title=f"RG6 Hidden Prestage {TAG}",
                verification_status="VERIFICATION_REQUIRED", processing_status="COMPLETED",
                workflow_state="FACULTY_ASSOCIATION_PENDING",
                uploader_id=up_a, department_id=dept_a,
            ))
            await db.flush()
            db.add(IpContributor(
                id=f"rg6-cb-{TAG}", ip_record_id=rec_post, user_id=co_b,
                name="RG6 Co B", contributor_type="INTERNAL_FACULTY",
                is_external=False, department=dept_b, match_status="CONFIRMED_INTERNAL",
            ))
            db.add(IpContributor(
                id=f"rg6-ext-{TAG}", ip_record_id=rec_post, user_id=None,
                name="RG6 Ext C", contributor_type="EXTERNAL",
                is_external=True, department=dept_c, match_status="EXTERNAL",
            ))
            db.add(DuplicateCase(
                id=dup_post, ip_record_id_1=rec_post, ip_record_id_2=rec_post,
                detection_method="EXACT", confidence=0.99, status="OPEN",
            ))
            db.add(DuplicateCase(
                id=dup_pre, ip_record_id_1=rec_pre, ip_record_id_2=rec_pre,
                detection_method="EXACT", confidence=0.99, status="OPEN",
            ))
            db.add(ConflictCase(
                id=conf_post, ip_record_id=rec_post, conflict_type="TITLE",
                field_name="title", detected_value="A", expected_value="B",
                severity="MEDIUM", description="post", status="OPEN",
            ))
            db.add(ConflictCase(
                id=conf_pre, ip_record_id=rec_pre, conflict_type="TITLE",
                field_name="title", detected_value="A", expected_value="B",
                severity="MEDIUM", description="pre", status="OPEN",
            ))
            await db.commit()

    async def _teardown():
        async with get_async_session_context() as db:
            uids = [up_a, co_b, hod_a, hod_b, hod_c]
            await db.execute(delete(ConflictCase).where(ConflictCase.id.in_([conf_post, conf_pre])))
            await db.execute(delete(DuplicateCase).where(DuplicateCase.id.in_([dup_post, dup_pre])))
            await db.execute(delete(IpContributor).where(IpContributor.ip_record_id.in_(all_recs)))
            await db.execute(delete(IpRecord).where(IpRecord.id.in_(all_recs)))
            await db.execute(delete(User).where(User.id.in_(uids)))
            await db.execute(delete(Department).where(Department.id.in_([dept_a, dept_b, dept_c])))
            await db.commit()

    asyncio.run(_setup())
    try:
        with TestClient(app) as client:
            co_b_hdrs = _h(client, _tok(co_b, "faculty", dept_b))
            ha_hdrs = _h(client, _tok(hod_a, "hod_admin", dept_a))
            hb_hdrs = _h(client, _tok(hod_b, "hod_admin", dept_b))
            hc_hdrs = _h(client, _tok(hod_c, "hod_admin", dept_c))

            import io, zipfile
            # Faculty collaborator sees accepted rec_post in Search, Suggestions, AND Export
            sr_b = client.get(f"/api/v1/search/?query={TAG}", headers=co_b_hdrs).json()
            assert [r["id"] for r in sr_b["results"]] == [rec_post]
            sug_b = client.get(f"/api/v1/search/suggestions?q={TAG}", headers=co_b_hdrs).json()
            assert sug_b["suggestions"] == [f"RG6 Collab Visible {TAG}"]
            exp_b = client.post("/api/v1/exports/?format=excel", json={"filters": {"query": TAG}}, headers=co_b_hdrs)
            assert exp_b.status_code == 202
            dl_b_bytes = client.get(f"/api/v1/exports/{exp_b.json()['job_id']}/download", headers=co_b_hdrs).content
            with zipfile.ZipFile(io.BytesIO(dl_b_bytes)) as zf:
                dl_b_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
            assert f"RG6 Collab Visible {TAG}" in dl_b_xml
            assert f"RG6 Collab Hidden {TAG}" not in dl_b_xml

            # Both HOD-A and multi-dept HOD-B see rec_post ONLY (never rec_pre) in Search + Export + Duplicates + Conflicts
            for hdrs in (ha_hdrs, hb_hdrs):
                sr = client.get(f"/api/v1/search/?query={TAG}", headers=hdrs).json()
                assert [r["id"] for r in sr["results"]] == [rec_post]
                exp = client.post("/api/v1/exports/?format=excel", json={"filters": {"query": TAG}}, headers=hdrs)
                assert exp.status_code == 202
                dl_bytes = client.get(f"/api/v1/exports/{exp.json()['job_id']}/download", headers=hdrs).content
                with zipfile.ZipFile(io.BytesIO(dl_bytes)) as zf:
                    dl_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
                assert f"RG6 Collab Visible {TAG}" in dl_xml
                assert f"RG6 Collab Hidden {TAG}" not in dl_xml

                dups = client.get("/api/v1/duplicates/", headers=hdrs).json()
                assert [d["id"] for d in dups["duplicate_cases"] if TAG in d["id"]] == [dup_post]
                confs = client.get("/api/v1/conflicts/", headers=hdrs).json()
                assert [c["id"] for c in confs["conflicts"] if TAG in c["id"]] == [conf_post]

            # HOD-C (only referenced by an EXTERNAL contributor) sees nothing
            assert client.get(f"/api/v1/search/?query={TAG}", headers=hc_hdrs).json()["results"] == []
            exp_c = client.post("/api/v1/exports/?format=excel", json={"filters": {"query": TAG}}, headers=hc_hdrs)
            dl_c_bytes = client.get(f"/api/v1/exports/{exp_c.json()['job_id']}/download", headers=hc_hdrs).content
            with zipfile.ZipFile(io.BytesIO(dl_c_bytes)) as zf:
                dl_c_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
            assert TAG not in dl_c_xml
            assert [d for d in client.get("/api/v1/duplicates/", headers=hc_hdrs).json()["duplicate_cases"] if TAG in d["id"]] == []
            assert [c for c in client.get("/api/v1/conflicts/", headers=hc_hdrs).json()["conflicts"] if TAG in c["id"]] == []
    finally:
        asyncio.run(_teardown())
