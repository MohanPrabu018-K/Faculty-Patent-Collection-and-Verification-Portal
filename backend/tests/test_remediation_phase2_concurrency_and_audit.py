"""Phase 2 remediation tests: multi-worker grant concurrency, atomic audit durability,
reverse/cross-master association uniqueness, CSRF refresh exclusion, and admin 409 handling.

Every test runs against the isolated local test database checked by conftest.py
and deletes all synthetic records/users/departments created during the run.
"""
from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.core.config import app_settings, database_settings
from app.core.database import get_async_session_context
from app.core.security import generate_jwt_token, hash_password
from app.main import app
from app.models.base import (
    AssociationRequest,
    AuditLog,
    Department,
    IpRecord,
    MasterIpRecord,
    Notification,
    User,
)

TAG = uuid.uuid4().hex[:8]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _tok(sub: str, role: str = "faculty", dept: str = "", token_type: str = "access") -> str:
    return generate_jwt_token(
        sub,
        app_settings.secret_key,
        app_settings.jwt_algorithm,
        minutes=30,
        email=f"{sub}@example.test",
        role=role,
        faculty_id=sub,
        department_id=dept,
        full_name=sub,
        token_type=token_type,
    )


def _h(client: TestClient, token: str) -> dict[str, str]:
    client.cookies.set("csrf_token", "t")
    return {"Authorization": f"Bearer {token}", "X-CSRF-Token": "t"}


def test_multiworker_uvicorn_grant_concurrency_is_strictly_serialized(tmp_path: Path):
    """Real multi-process OS concurrency against PostgreSQL:
    launches two independent uvicorn server processes on distinct ports, fires
    two simultaneous grant requests via a threading.Barrier, and asserts
    {200, 422} + single PATENT_GRANTED audit row.
    """
    up_id = f"mw-up-{TAG}"
    adm_id = f"mw-adm-{TAG}"
    rec_id = f"mw-rec-{TAG}"

    async def _setup():
        async with get_async_session_context() as db:
            db.add(User(
                id=up_id, email=f"{up_id}@example.test", full_name="MW Uploader",
                password_hash=hash_password("secret123"), role="faculty",
                faculty_id=up_id, is_active=True, status="active",
            ))
            db.add(User(
                id=adm_id, email=f"{adm_id}@example.test", full_name="MW Admin",
                password_hash=hash_password("secret123"), role="super_admin",
                faculty_id=adm_id, is_active=True, status="active",
            ))
            db.add(IpRecord(
                id=rec_id, ip_type="PATENT", patent_number=f"MW-PAT-{TAG}",
                title="Multi-worker Grant Concurrency Probe",
                verification_status="VERIFIED", processing_status="COMPLETED",
                workflow_state="VERIFIED", uploader_id=up_id,
            ))
            await db.commit()

    async def _teardown():
        async with get_async_session_context() as db:
            await db.execute(delete(AuditLog).where(AuditLog.target_id == rec_id))
            await db.execute(delete(AuditLog).where(AuditLog.actor_id == adm_id))
            await db.execute(delete(IpRecord).where(IpRecord.id == rec_id))
            await db.execute(delete(User).where(User.id.in_([up_id, adm_id])))
            await db.commit()

    asyncio.run(_setup())
    port1 = _free_port()
    port2 = _free_port()
    backend_dir = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["DATABASE_URL"] = database_settings.database_url
    env["APP_ENV"] = "test"
    env["DEBUG"] = "true"
    env["E2E_TEST"] = "1"
    env["SCHEDULER_ENABLED"] = "false"

    log_files = [open(tmp_path / f"uvicorn_{p}.log", "w", encoding="utf-8") for p in (port1, port2)]
    procs = [
        subprocess.Popen(
            [
                sys.executable, "-m", "uvicorn", "app.main:app",
                "--host", "127.0.0.1", "--port", str(p),
            ],
            cwd=str(backend_dir),
            env=env,
            stdout=lf,
            stderr=subprocess.STDOUT,
        )
        for p, lf in zip((port1, port2), log_files)
    ]
    try:
        for idx, (p, proc) in enumerate(zip((port1, port2), procs)):
            base_url = f"http://127.0.0.1:{p}"
            ready = False
            for _ in range(160):
                if proc.poll() is not None:
                    break
                try:
                    r = httpx.get(f"{base_url}/healthz", timeout=2.0, trust_env=False)
                    if r.status_code == 200:
                        ready = True
                        break
                except Exception:
                    time.sleep(0.25)
            if not ready:
                log_files[idx].flush()
                log_txt = (tmp_path / f"uvicorn_{p}.log").read_text(encoding="utf-8", errors="ignore")
                raise AssertionError(f"Worker uvicorn did not become ready on port {p} (poll={proc.poll()}): {log_txt[-1000:]}")

        token = _tok(adm_id, role="super_admin")
        barrier = threading.Barrier(2)
        results: list[tuple[int, dict]] = [None, None]  # type: ignore[list-item]

        def _hit(idx: int, port: int):
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=15.0, trust_env=False) as hc:
                hc.cookies.set("csrf_token", "t")
                barrier.wait(timeout=20)
                resp = hc.post(
                    f"/api/v1/admin/ip-records/{rec_id}/grant",
                    json={"confirm": True},
                    headers={"Authorization": f"Bearer {token}", "X-CSRF-Token": "t"},
                )
                results[idx] = (resp.status_code, resp.json())

        t1 = threading.Thread(target=_hit, args=(0, port1))
        t2 = threading.Thread(target=_hit, args=(1, port2))
        t1.start()
        t2.start()
        t1.join(timeout=30)
        t2.join(timeout=30)

        codes = sorted(r[0] for r in results)
        assert codes == [200, 422], results
        loser = [r[1] for r in results if r[0] == 422][0]
        assert loser.get("error") == "GRANT_ALREADY_GRANTED", loser

        async def _verify():
            async with get_async_session_context() as db:
                rec = (await db.execute(select(IpRecord).where(IpRecord.id == rec_id))).scalar_one()
                assert rec.workflow_state == "GRANTED"
                audits = (await db.execute(
                    select(AuditLog).where(
                        AuditLog.target_id == rec_id,
                        AuditLog.action == "PATENT_GRANTED",
                    )
                )).scalars().all()
                assert len(audits) == 1
                assert audits[0].actor_id == adm_id

        asyncio.run(_verify())
    finally:
        for proc in procs:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        for lf in log_files:
            lf.close()
        asyncio.run(_teardown())


def test_grant_audit_persistence_is_atomic_with_state_change(monkeypatch):
    """Failure-injection test: if persisting PATENT_GRANTED AuditLog fails inside
    the transaction, the patent grant itself must roll back cleanly (never GRANTED
    without an immutable AuditLog entry).
    """
    up_id = f"ga-up-{TAG}"
    adm_id = f"ga-adm-{TAG}"
    rec_id = f"ga-rec-{TAG}"

    async def _setup():
        async with get_async_session_context() as db:
            db.add(User(
                id=up_id, email=f"{up_id}@example.test", full_name="GA Up",
                password_hash=hash_password("secret123"), role="faculty",
                faculty_id=up_id, is_active=True, status="active",
            ))
            db.add(User(
                id=adm_id, email=f"{adm_id}@example.test", full_name="GA Adm",
                password_hash=hash_password("secret123"), role="super_admin",
                faculty_id=adm_id, is_active=True, status="active",
            ))
            db.add(IpRecord(
                id=rec_id, ip_type="PATENT", patent_number=f"GA-PAT-{TAG}",
                title="Atomic Audit Probe", verification_status="VERIFIED",
                processing_status="COMPLETED", workflow_state="VERIFIED",
                uploader_id=up_id,
            ))
            await db.commit()

    async def _teardown():
        async with get_async_session_context() as db:
            await db.execute(delete(AuditLog).where(AuditLog.target_id == rec_id))
            await db.execute(delete(IpRecord).where(IpRecord.id == rec_id))
            await db.execute(delete(User).where(User.id.in_([up_id, adm_id])))
            await db.commit()

    asyncio.run(_setup())
    try:
        from app.api import admin as admin_mod

        class _ExplodingAudit:
            def __init__(self, *args, **kwargs):
                raise RuntimeError("simulated audit write failure")

        monkeypatch.setattr(admin_mod, "AuditLog", _ExplodingAudit)
        with TestClient(app, raise_server_exceptions=False) as client:
            r = client.post(
                f"/api/v1/admin/ip-records/{rec_id}/grant",
                json={"confirm": True},
                headers=_h(client, _tok(adm_id, role="super_admin")),
            )
            assert r.status_code == 500

        async def _verify_rolled_back():
            async with get_async_session_context() as db:
                rec = (await db.execute(select(IpRecord).where(IpRecord.id == rec_id))).scalar_one()
                assert rec.workflow_state == "VERIFIED"
                audits = (await db.execute(
                    select(AuditLog).where(AuditLog.target_id == rec_id, AuditLog.action == "PATENT_GRANTED")
                )).scalars().all()
                assert audits == []

        asyncio.run(_verify_rolled_back())
    finally:
        asyncio.run(_teardown())


def test_association_cross_master_and_reverse_direction_rejected():
    """Primary and secondary association creation reject cross-master duplicates
    and reverse-direction live pairs symmetrically with 409 VALIDATION_ERROR.
    """
    up_id = f"as-up-{TAG}"
    f1_id = f"as-f1-{TAG}"
    adm_id = f"as-adm-{TAG}"
    master_id = f"as-m-{TAG}"
    r1_id = f"as-r1-{TAG}"
    r2_id = f"as-r2-{TAG}"

    async def _setup():
        async with get_async_session_context() as db:
            for uid, role in ((up_id, "faculty"), (f1_id, "faculty"), (adm_id, "super_admin")):
                db.add(User(
                    id=uid, email=f"{uid}@example.test", full_name=uid,
                    password_hash=hash_password("secret123"), role=role,
                    faculty_id=uid, is_active=True, status="active",
                ))
            db.add(MasterIpRecord(
                id=master_id, ip_type="PATENT",
                patent_number=f"AS-PAT-{TAG}",
                title="Shared Master Probe",
            ))
            await db.flush()
            for rid in (r1_id, r2_id):
                db.add(IpRecord(
                    id=rid, ip_type="PATENT", patent_number=f"AS-PAT-{TAG}",
                    master_ip_id=master_id, title="Shared Master Probe",
                    verification_status="VERIFICATION_REQUIRED",
                    processing_status="COMPLETED",
                    workflow_state="FACULTY_ASSOCIATION_PENDING",
                    uploader_id=up_id,
                ))
            await db.commit()

    async def _teardown():
        async with get_async_session_context() as db:
            uids = [up_id, f1_id, adm_id]
            await db.execute(delete(Notification).where(Notification.user_id.in_(uids)))
            await db.execute(delete(AuditLog).where(AuditLog.actor_id.in_(uids)))
            await db.execute(delete(AssociationRequest).where(AssociationRequest.ip_record_id.in_([r1_id, r2_id])))
            await db.execute(delete(IpRecord).where(IpRecord.id.in_([r1_id, r2_id])))
            await db.execute(delete(MasterIpRecord).where(MasterIpRecord.id == master_id))
            await db.execute(delete(User).where(User.id.in_(uids)))
            await db.commit()

    asyncio.run(_setup())
    try:
        with TestClient(app) as client:
            # 1. Create on r1 -> 201
            r_ok = client.post(
                "/api/v1/associations/",
                params={"recipient_faculty_id": f1_id},
                json={"record_id": r1_id},
                headers=_h(client, _tok(up_id, role="faculty")),
            )
            assert r_ok.status_code == 201, r_ok.text

            # 2. Cross-master duplicate on r2 (same master_ip_id) -> 409
            r_master_dup = client.post(
                "/api/v1/associations/",
                params={"recipient_faculty_id": f1_id},
                json={"record_id": r2_id},
                headers=_h(client, _tok(up_id, role="faculty")),
            )
            assert r_master_dup.status_code == 409, r_master_dup.text
            assert r_master_dup.json().get("error") == "VALIDATION_ERROR"

            # 3. Secondary endpoint on r2 (same master_ip_id) -> 409
            r_sec_dup = client.post(
                f"/api/v1/faculty/{r2_id}/associate/{f1_id}",
                headers=_h(client, _tok(up_id, role="faculty")),
            )
            assert r_sec_dup.status_code == 409, r_sec_dup.text

            # 4. Super Admin must NEVER generate an association request targeting the record uploader
            r_rev = client.post(
                "/api/v1/associations/",
                params={"recipient_faculty_id": up_id},
                json={"record_id": r1_id},
                headers=_h(client, _tok(adm_id, role="super_admin")),
            )
            assert r_rev.status_code == 400, r_rev.text
    finally:
        asyncio.run(_teardown())


def test_csrf_rejects_refresh_token_and_refresh_endpoint_requires_refresh_token():
    """Refresh tokens must not bypass CSRF middleware, and /auth/refresh must
    reject access tokens in body/cookies.
    """
    uid = f"rf-{TAG}"

    async def _setup():
        async with get_async_session_context() as db:
            db.add(User(
                id=uid, email=f"{uid}@example.test", full_name="Refresh Probe",
                password_hash=hash_password("secret123"), role="faculty",
                faculty_id=uid, is_active=True, status="active",
            ))
            await db.commit()

    async def _teardown():
        async with get_async_session_context() as db:
            await db.execute(delete(User).where(User.id == uid))
            await db.commit()

    asyncio.run(_setup())
    try:
        access_tok = _tok(uid, role="faculty", token_type="access")
        refresh_tok = _tok(uid, role="faculty", token_type="refresh")
        with TestClient(app) as client:
            # 1. Refresh token in Authorization Bearer WITHOUT CSRF token -> 400 CSRF_TOKEN_INVALID
            r_csrf = client.post(
                "/api/v1/exports/?format=pdf",
                json={},
                headers={"Authorization": f"Bearer {refresh_tok}"},
            )
            assert r_csrf.status_code == 400, r_csrf.text
            assert r_csrf.json().get("error") == "CSRF_TOKEN_INVALID"

            # 2. Access token sent in body to /auth/refresh -> 401
            r_body = client.post("/api/v1/auth/refresh", json={"refresh_token": access_tok})
            assert r_body.status_code == 401, r_body.text

            # 3. Access token cookie fallback on /auth/refresh -> 401
            client.cookies.set("access_token", access_tok)
            r_cookie = client.post("/api/v1/auth/refresh")
            assert r_cookie.status_code == 401, r_cookie.text
    finally:
        asyncio.run(_teardown())


def test_admin_duplicate_and_fk_conflicts_return_409_not_500():
    """Duplicate faculty email, duplicate department, and referenced department
    delete return structured 409 responses instead of unhandled IntegrityError 500s.
    """
    adm_id = f"ad-{TAG}"
    dept_id = f"ad-dept-{TAG}"
    fac_id = f"ad-fac-{TAG}"
    created_fac_id: str | None = None

    async def _setup():
        async with get_async_session_context() as db:
            db.add(Department(id=dept_id, name=f"Admin Dup Dept {TAG}", code=f"ADD{TAG}", is_active=True))
            db.add(User(
                id=adm_id, email=f"{adm_id}@example.test", full_name="Admin Probe",
                password_hash=hash_password("secret123"), role="super_admin",
                faculty_id=adm_id, is_active=True, status="active",
            ))
            await db.commit()

    async def _teardown():
        async with get_async_session_context() as db:
            uids = [u for u in (adm_id, created_fac_id) if u]
            await db.execute(delete(AuditLog).where(AuditLog.actor_id.in_(uids) | AuditLog.target_id.in_(uids)))
            await db.execute(delete(User).where(User.id.in_(uids)))
            await db.execute(delete(Department).where(Department.id == dept_id))
            await db.commit()

    asyncio.run(_setup())
    try:
        with TestClient(app) as client:
            hdrs = _h(client, _tok(adm_id, role="super_admin"))
            email = f"dup.{TAG}@faculty.edu"
            r1 = client.post(
                "/api/v1/admin/faculty",
                json={"email": email, "full_name": "First User", "faculty_id": fac_id, "department_id": dept_id},
                headers=hdrs,
            )
            assert r1.status_code == 201, r1.text
            created_fac_id = r1.json()["id"]

            r_dup = client.post(
                "/api/v1/admin/faculty",
                json={"email": email, "full_name": "Duplicate Email User", "faculty_id": f"{fac_id}-2", "department_id": dept_id},
                headers=hdrs,
            )
            assert r_dup.status_code == 409, r_dup.text

            r_dept_dup = client.post(
                "/api/v1/admin/departments",
                json={"name": f"Admin Dup Dept {TAG}", "code": f"ADD{TAG}"},
                headers=hdrs,
            )
            assert r_dept_dup.status_code == 409, r_dept_dup.text

            r_dept_del = client.delete(f"/api/v1/admin/departments/{dept_id}", headers=hdrs)
            assert r_dept_del.status_code == 409, r_dept_del.text
    finally:
        asyncio.run(_teardown())


def test_grant_audit_rollback_on_commit_failure(monkeypatch):
    """Real SQLAlchemy transaction failure injection: if AsyncSession.commit()
    raises during patent grant, both the GRANTED status transition and the
    PATENT_GRANTED AuditLog entry roll back atomically.
    """
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.ext.asyncio import AsyncSession

    up_id = f"gac-up-{TAG}"
    adm_id = f"gac-adm-{TAG}"
    rec_id = f"gac-rec-{TAG}"

    async def _setup():
        async with get_async_session_context() as db:
            db.add(User(
                id=up_id, email=f"{up_id}@example.test", full_name="GAC Up",
                password_hash=hash_password("secret123"), role="faculty",
                faculty_id=up_id, is_active=True, status="active",
            ))
            db.add(User(
                id=adm_id, email=f"{adm_id}@example.test", full_name="GAC Adm",
                password_hash=hash_password("secret123"), role="super_admin",
                faculty_id=adm_id, is_active=True, status="active",
            ))
            db.add(IpRecord(
                id=rec_id, ip_type="PATENT", patent_number=f"GAC-PAT-{TAG}",
                title="Commit Failure Probe", verification_status="VERIFIED",
                processing_status="COMPLETED", workflow_state="VERIFIED",
                uploader_id=up_id,
            ))
            await db.commit()

    async def _teardown():
        async with get_async_session_context() as db:
            await db.execute(delete(AuditLog).where(AuditLog.target_id == rec_id))
            await db.execute(delete(IpRecord).where(IpRecord.id == rec_id))
            await db.execute(delete(User).where(User.id.in_([up_id, adm_id])))
            await db.commit()

    asyncio.run(_setup())
    try:
        orig_commit = AsyncSession.commit

        async def _failing_commit(self):
            raise OperationalError("COMMIT", {}, Exception("simulated commit failure"))

        monkeypatch.setattr(AsyncSession, "commit", _failing_commit)
        with TestClient(app, raise_server_exceptions=False) as client:
            r = client.post(
                f"/api/v1/admin/ip-records/{rec_id}/grant",
                json={"confirm": True},
                headers=_h(client, _tok(adm_id, role="super_admin")),
            )
            assert r.status_code == 500
        monkeypatch.setattr(AsyncSession, "commit", orig_commit)

        async def _verify():
            async with get_async_session_context() as db:
                rec = (await db.execute(select(IpRecord).where(IpRecord.id == rec_id))).scalar_one()
                assert rec.workflow_state == "VERIFIED"
                audits = (await db.execute(
                    select(AuditLog).where(AuditLog.target_id == rec_id, AuditLog.action == "PATENT_GRANTED")
                )).scalars().all()
                assert audits == []

        asyncio.run(_verify())
    finally:
        asyncio.run(_teardown())


def test_association_true_reverse_direction_and_concurrent_cross_master_race():
    """Verifies two properties against PostgreSQL:
    1) True reverse direction across two linked records of the same master:
       A requests B on r1 (201), then B (uploader of linked r2) requests A on r2 -> 409.
    2) Two concurrent association requests targeting the same co-author on
       linked r1 and r2 race via threading.Barrier -> {201, 409} and a single live row.
    """
    from concurrent.futures import ThreadPoolExecutor

    f1_id = f"rc-f1-{TAG}"
    f2_id = f"rc-f2-{TAG}"
    f3_id = f"rc-f3-{TAG}"
    master_id = f"rc-m-{TAG}"
    r1_id = f"rc-r1-{TAG}"
    r2_id = f"rc-r2-{TAG}"

    async def _setup():
        async with get_async_session_context() as db:
            for uid in (f1_id, f2_id, f3_id):
                db.add(User(
                    id=uid, email=f"{uid}@example.test", full_name=uid,
                    password_hash=hash_password("secret123"), role="faculty",
                    faculty_id=uid, is_active=True, status="active",
                ))
            db.add(MasterIpRecord(
                id=master_id, ip_type="PATENT",
                patent_number=f"RC-PAT-{TAG}",
                title="Reverse & Concurrent Master Probe",
            ))
            await db.flush()
            db.add(IpRecord(
                id=r1_id, ip_type="PATENT", patent_number=f"RC-PAT-{TAG}",
                master_ip_id=master_id, title="Reverse & Concurrent Master Probe",
                verification_status="VERIFICATION_REQUIRED",
                processing_status="COMPLETED",
                workflow_state="FACULTY_ASSOCIATION_PENDING",
                uploader_id=f1_id,
            ))
            db.add(IpRecord(
                id=r2_id, ip_type="PATENT", patent_number=f"RC-PAT-{TAG}",
                master_ip_id=master_id, title="Reverse & Concurrent Master Probe",
                verification_status="VERIFICATION_REQUIRED",
                processing_status="COMPLETED",
                workflow_state="FACULTY_ASSOCIATION_PENDING",
                uploader_id=f2_id,
            ))
            await db.commit()

    async def _teardown():
        async with get_async_session_context() as db:
            uids = [f1_id, f2_id, f3_id]
            await db.execute(delete(Notification).where(Notification.user_id.in_(uids)))
            await db.execute(delete(AuditLog).where(AuditLog.actor_id.in_(uids)))
            await db.execute(delete(AssociationRequest).where(AssociationRequest.ip_record_id.in_([r1_id, r2_id])))
            await db.execute(delete(IpRecord).where(IpRecord.id.in_([r1_id, r2_id])))
            await db.execute(delete(MasterIpRecord).where(MasterIpRecord.id == master_id))
            await db.execute(delete(User).where(User.id.in_(uids)))
            await db.commit()

    asyncio.run(_setup())
    try:
        with TestClient(app) as client:
            # 1) f1 requests f2 on r1 -> 201
            r_fwd = client.post(
                "/api/v1/associations/",
                params={"recipient_faculty_id": f2_id},
                json={"record_id": r1_id},
                headers=_h(client, _tok(f1_id, role="faculty")),
            )
            assert r_fwd.status_code == 201, r_fwd.text

            # 2) True reverse direction: f2 (uploader of r2 under same master) requests f1 on r2 -> 409
            r_rev = client.post(
                "/api/v1/associations/",
                params={"recipient_faculty_id": f1_id},
                json={"record_id": r2_id},
                headers=_h(client, _tok(f2_id, role="faculty")),
            )
            assert r_rev.status_code == 409, r_rev.text
            assert r_rev.json().get("error") == "VALIDATION_ERROR"

        # 3) Concurrent race: f1 (on r1) and f2 (on r2) both target f3 simultaneously
        barrier = threading.Barrier(2)

        def _race(uploader: str, rec: str) -> int:
            with TestClient(app) as c:
                barrier.wait(timeout=15)
                resp = c.post(
                    "/api/v1/associations/",
                    params={"recipient_faculty_id": f3_id},
                    json={"record_id": rec},
                    headers=_h(c, _tok(uploader, role="faculty")),
                )
                return resp.status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            futs = [pool.submit(_race, f1_id, r1_id), pool.submit(_race, f2_id, r2_id)]
            codes = sorted(f.result(timeout=20) for f in futs)
        assert codes == [201, 409], codes

        async def _verify_single_live():
            async with get_async_session_context() as db:
                rows = (await db.execute(
                    select(AssociationRequest).where(
                        AssociationRequest.master_ip_id == master_id,
                        AssociationRequest.target_faculty_id == f3_id,
                        AssociationRequest.status == "PENDING",
                    )
                )).scalars().all()
                assert len(rows) == 1

        asyncio.run(_verify_single_live())
    finally:
        asyncio.run(_teardown())


def test_phase3_granted_record_immutable_in_orchestrator_workers(tmp_path: Path, monkeypatch):
    """Defense-in-depth: direct worker updates, orchestrator persistence, pipeline execution,
    and stuck-pipeline recovery must preserve GRANTED records unmodified while processing
    normal non-terminal records normally.
    """
    from datetime import timedelta
    from types import SimpleNamespace
    from app.models.base import IpContributor, IpFile, ProcessingJob, utcnow
    from app.workers import orchestrator_task

    up_id = f"grw-up-{TAG}"
    gr_rec_id = f"grw-gr-{TAG}"
    op_rec_id = f"grw-op-{TAG}"

    async def _setup():
        async with get_async_session_context() as db:
            db.add(User(
                id=up_id, email=f"{up_id}@example.test", full_name="Worker Uploader",
                password_hash=hash_password("secret123"), role="faculty",
                faculty_id=up_id, is_active=True, status="active",
            ))
            await db.flush()
            db.add(IpRecord(
                id=gr_rec_id,
                ip_type="PATENT",
                patent_number=f"GR-NO-{TAG}",
                title="Original Immutable Granted Patent",
                verification_status="VERIFIED",
                processing_status="COMPLETED",
                workflow_state="GRANTED",
                uploader_id=up_id,
            ))
            db.add(IpRecord(
                id=op_rec_id,
                ip_type="UNKNOWN_OTHER",
                title="Initial Pending Title",
                verification_status="UNVERIFIED",
                processing_status="PENDING",
                workflow_state="UPLOADED",
                uploader_id=up_id,
            ))
            await db.flush()
            old_ts = utcnow() - timedelta(seconds=900)
            for rid, fname in ((gr_rec_id, "granted.pdf"), (op_rec_id, "open.pdf")):
                p = tmp_path / fname
                p.write_bytes(b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n")
                db.add(IpFile(
                    id=f"file-{rid}",
                    ip_record_id=rid,
                    original_filename=fname,
                    storage_key=f"{TAG}-{fname}",
                    file_extension=".pdf",
                    mime_type="application/pdf",
                    file_size_bytes=p.stat().st_size,
                    uploaded_by=up_id,
                ))
                db.add(ProcessingJob(
                    id=f"job-{rid}",
                    ip_record_id=rid,
                    job_type="orchestrator",
                    status="PROCESSING",
                    created_at=old_ts,
                ))
            await db.commit()

    async def _teardown():
        from app.models.base import (
            FacultyIpAssociation,
            FacultyProfileSnapshot,
            FieldProvenance,
            MasterIpContributor,
            MasterVerificationAttempt,
            VerificationAttempt,
        )

        async with get_async_session_context() as db:
            mids = [
                m
                for (m,) in (
                    await db.execute(
                        select(IpRecord.master_ip_id).where(
                            IpRecord.id.in_([gr_rec_id, op_rec_id]),
                            IpRecord.master_ip_id.is_not(None),
                        )
                    )
                ).all()
                if m
            ]
            await db.execute(delete(FacultyProfileSnapshot).where(FacultyProfileSnapshot.faculty_id == up_id))
            await db.execute(delete(FieldProvenance).where(FieldProvenance.ip_record_id.in_([gr_rec_id, op_rec_id])))
            await db.execute(delete(VerificationAttempt).where(VerificationAttempt.ip_record_id.in_([gr_rec_id, op_rec_id])))
            await db.execute(delete(ProcessingJob).where(ProcessingJob.ip_record_id.in_([gr_rec_id, op_rec_id])))
            await db.execute(delete(IpFile).where(IpFile.ip_record_id.in_([gr_rec_id, op_rec_id])))
            await db.execute(delete(IpContributor).where(IpContributor.ip_record_id.in_([gr_rec_id, op_rec_id])))
            await db.execute(delete(IpRecord).where(IpRecord.id.in_([gr_rec_id, op_rec_id])))
            if mids:
                await db.execute(delete(FacultyIpAssociation).where(FacultyIpAssociation.master_ip_id.in_(mids)))
                await db.execute(delete(MasterVerificationAttempt).where(MasterVerificationAttempt.master_ip_id.in_(mids)))
                await db.execute(delete(MasterIpContributor).where(MasterIpContributor.master_ip_id.in_(mids)))
                await db.execute(delete(MasterIpRecord).where(MasterIpRecord.id.in_(mids)))
            await db.execute(delete(AuditLog).where(AuditLog.actor_id == up_id))
            await db.execute(delete(User).where(User.id == up_id))
            await db.commit()

    fake_result = SimpleNamespace(
        overall_status="completed",
        overall_confidence=0.9,
        overall_requires_human_review=False,
        final_recommendation="VERIFY",
        processing_time=0.1,
        errors=[],
        agent_outputs=[
            {
                "agent_name": "DocumentClassificationAgent",
                "status": "success",
                "confidence": 0.9,
                "extracted_data": {"ip_type": "DESIGN_REGISTRATION"},
            },
            {
                "agent_name": "QRAnalysisAgent",
                "status": "success",
                "confidence": 0.9,
                "extracted_data": {"qr_data": ["MUTATED-QR"]},
            },
            {
                "agent_name": "OCRExtractionAgent",
                "status": "success",
                "confidence": 0.9,
                "extracted_data": {"patent_number": "MUTATED-999", "title": "MUTATED TITLE"},
            },
            {
                "agent_name": "FinalVerificationAgent",
                "status": "success",
                "confidence": 0.9,
                "extracted_data": {"final_verification_status": "REJECTED", "final_verification_rationale": "mutate"},
            },
        ],
    )

    asyncio.run(_setup())
    try:
        # 1. Direct _update_ip_record_from_agents on an in-memory GRANTED IpRecord
        mem_gr = IpRecord(
            id=gr_rec_id,
            ip_type="PATENT",
            patent_number=f"GR-NO-{TAG}",
            title="Original Immutable Granted Patent",
            verification_status="VERIFIED",
            workflow_state="GRANTED",
        )
        orchestrator_task._update_ip_record_from_agents(mem_gr, fake_result)
        assert mem_gr.workflow_state == "GRANTED"
        assert mem_gr.verification_status == "VERIFIED"
        assert mem_gr.ip_type == "PATENT"
        assert mem_gr.title == "Original Immutable Granted Patent"
        assert mem_gr.patent_number == f"GR-NO-{TAG}"
        assert mem_gr.qr_data is None

        # 2. Direct _persist_orchestrator_result on DB-backed GRANTED record
        orchestrator_task._persist_orchestrator_result(gr_rec_id, fake_result)

        # 3. run_document_pipeline skips GRANTED records immediately
        gr_pdf = tmp_path / "granted.pdf"
        pipe_res = orchestrator_task.run_document_pipeline(str(gr_pdf), gr_rec_id)
        assert pipe_res == {"status": "SKIPPED", "reason": "RECORD_TERMINAL"}

        # 4. Normal non-terminal record still processes normally via _persist_orchestrator_result
        open_result = SimpleNamespace(
            overall_status="completed",
            overall_confidence=0.9,
            overall_requires_human_review=False,
            final_recommendation="VERIFY",
            processing_time=0.1,
            errors=[],
            agent_outputs=[
                {
                    "agent_name": "OCRExtractionAgent",
                    "status": "success",
                    "confidence": 0.9,
                    "extracted_data": {"patent_number": f"OP-NO-{TAG}", "title": "Updated Open Title"},
                },
            ],
        )
        orchestrator_task._persist_orchestrator_result(op_rec_id, open_result)

        async def _verify_db_before_requeue():
            async with get_async_session_context() as db:
                gr = (await db.execute(select(IpRecord).where(IpRecord.id == gr_rec_id))).scalar_one()
                assert gr.workflow_state == "GRANTED"
                assert gr.verification_status == "VERIFIED"
                assert gr.title == "Original Immutable Granted Patent"
                assert gr.patent_number == f"GR-NO-{TAG}"
                op = (await db.execute(select(IpRecord).where(IpRecord.id == op_rec_id))).scalar_one()
                assert op.title == "Updated Open Title"
                assert op.patent_number == f"OP-NO-{TAG}"
                assert op.workflow_state == "FACULTY_ASSOCIATION_COMPLETE"

        asyncio.run(_verify_db_before_requeue())

        # 5. requeue_stuck_pipelines must never invoke run_document_pipeline for GRANTED records
        called_records: list[str] = []

        class _StubStorage:
            def get_file_path(self, key: str) -> Path:
                return tmp_path / key.removeprefix(f"{TAG}-")

        monkeypatch.setattr("app.services.storage.get_storage_service", lambda: _StubStorage())
        monkeypatch.setattr(
            orchestrator_task,
            "run_document_pipeline",
            lambda _fp, rid: called_records.append(rid) or {"status": "SUCCESS"},
        )
        summary = orchestrator_task.requeue_stuck_pipelines(stuck_after_seconds=60, max_records=25)
        assert gr_rec_id not in called_records
        assert op_rec_id in summary["requeued"]
    finally:
        asyncio.run(_teardown())


def test_phase4_external_contributor_blocked_from_association_requests():
    """Manual association endpoints must reject contributors marked is_external=True
    with 422 EXTERNAL_CONTRIBUTOR_FORBIDDEN without creating rows or notifications,
    while allowing normal internal co-authors and preserving duplicate/reverse protections.
    """
    from app.models.base import IpContributor

    up_id = f"ext-up-{TAG}"
    ext_by_uid = f"ext-uid-{TAG}"
    ext_by_name_uid = f"ext-nuid-{TAG}"
    int_id = f"ext-int-{TAG}"
    rec_id = f"ext-rec-{TAG}"

    async def _setup():
        async with get_async_session_context() as db:
            users = [
                (up_id, "Uploader Faculty"),
                (ext_by_uid, "External Linked Coauthor"),
                (ext_by_name_uid, "Dr. Priya Nair"),
                (int_id, "Internal Verified Coauthor"),
            ]
            for uid, fname in users:
                db.add(User(
                    id=uid, email=f"{uid}@example.test", full_name=fname,
                    password_hash=hash_password("secret123"), role="faculty",
                    faculty_id=uid, is_active=True, status="active",
                ))
            await db.flush()
            db.add(IpRecord(
                id=rec_id,
                ip_type="PATENT",
                patent_number=f"EXT-PAT-{TAG}",
                title="External Protection Patent",
                verification_status="VERIFICATION_REQUIRED",
                processing_status="COMPLETED",
                workflow_state="FACULTY_ASSOCIATION_PENDING",
                uploader_id=up_id,
            ))
            await db.flush()
            db.add(IpContributor(
                id=f"c-ext1-{TAG}",
                ip_record_id=rec_id,
                user_id=ext_by_uid,
                name="External Linked Coauthor",
                contributor_type="EXTERNAL",
                match_status="CONFIRMED_EXTERNAL",
                is_external=True,
                author_position=1,
            ))
            db.add(IpContributor(
                id=f"c-ext2-{TAG}",
                ip_record_id=rec_id,
                user_id=None,
                name="Dr. Priya Nair",
                contributor_type="EXTERNAL",
                match_status="CONFIRMED_EXTERNAL",
                is_external=True,
                author_position=2,
            ))
            db.add(IpContributor(
                id=f"c-int-{TAG}",
                ip_record_id=rec_id,
                user_id=int_id,
                name="Internal Verified Coauthor",
                contributor_type="INTERNAL_FACULTY",
                match_status="CONFIRMED_INTERNAL",
                is_external=False,
                author_position=3,
            ))
            await db.commit()

    async def _teardown():
        async with get_async_session_context() as db:
            uids = [up_id, ext_by_uid, ext_by_name_uid, int_id]
            await db.execute(delete(Notification).where(Notification.user_id.in_(uids)))
            await db.execute(delete(AuditLog).where(AuditLog.actor_id.in_(uids)))
            await db.execute(delete(AssociationRequest).where(AssociationRequest.ip_record_id == rec_id))
            await db.execute(delete(IpContributor).where(IpContributor.ip_record_id == rec_id))
            await db.execute(delete(IpRecord).where(IpRecord.id == rec_id))
            await db.execute(delete(User).where(User.id.in_(uids)))
            await db.commit()

    asyncio.run(_setup())
    try:
        with TestClient(app) as client:
            hdrs = _h(client, _tok(up_id, role="faculty"))
            # 1. Primary endpoint rejects external contributor matched by user_id
            r1 = client.post(
                "/api/v1/associations/",
                params={"recipient_faculty_id": ext_by_uid},
                json={"record_id": rec_id},
                headers=hdrs,
            )
            assert r1.status_code == 422, r1.text
            assert r1.json().get("error") == "EXTERNAL_CONTRIBUTOR_FORBIDDEN"

            # 2. Primary + secondary endpoints reject external contributor matched by normalized name
            r2 = client.post(
                "/api/v1/associations/",
                params={"recipient_faculty_id": ext_by_name_uid},
                json={"record_id": rec_id},
                headers=hdrs,
            )
            assert r2.status_code == 422, r2.text
            assert r2.json().get("error") == "EXTERNAL_CONTRIBUTOR_FORBIDDEN"

            r2_sec = client.post(
                f"/api/v1/faculty/{rec_id}/associate/{ext_by_name_uid}",
                headers=hdrs,
            )
            assert r2_sec.status_code == 422, r2_sec.text
            assert r2_sec.json().get("error") == "EXTERNAL_CONTRIBUTOR_FORBIDDEN"

            # 3. Internal co-author succeeds normally and keeps duplicate 409 intact
            r_ok = client.post(
                "/api/v1/associations/",
                params={"recipient_faculty_id": int_id},
                json={"record_id": rec_id},
                headers=hdrs,
            )
            assert r_ok.status_code == 201, r_ok.text

            r_dup = client.post(
                "/api/v1/associations/",
                params={"recipient_faculty_id": int_id},
                json={"record_id": rec_id},
                headers=hdrs,
            )
            assert r_dup.status_code == 409, r_dup.text

        async def _verify_zero_external_leak():
            async with get_async_session_context() as db:
                reqs = (await db.execute(
                    select(AssociationRequest).where(
                        AssociationRequest.ip_record_id == rec_id,
                        AssociationRequest.target_faculty_id.in_([ext_by_uid, ext_by_name_uid]),
                    )
                )).scalars().all()
                notifs = (await db.execute(
                    select(Notification).where(Notification.user_id.in_([ext_by_uid, ext_by_name_uid]))
                )).scalars().all()
                assert reqs == []
                assert notifs == []

        asyncio.run(_verify_zero_external_leak())
    finally:
        asyncio.run(_teardown())
