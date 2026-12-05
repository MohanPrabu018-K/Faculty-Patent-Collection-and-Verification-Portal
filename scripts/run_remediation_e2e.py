"""Isolated cross-browser Playwright acceptance runner targeting test_fpp ONLY.

Guarantees:
- Aborts unless DATABASE_URL points strictly to localhost/127.0.0.1 and database ``test_fpp``.
- Never touches faculty_portal_staging or Neon production DB.
- Seeds throwaway e2e-rem-* users/records, starts an isolated backend (port 18099)
  and frontend Vite server (port 15173) wired to it, executes Playwright across
  chromium + firefox + webkit, and deletes every seeded row + temp file in finally.
"""
from __future__ import annotations

import asyncio
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = ROOT / "backend"
FRONTEND_DIR = ROOT / "frontend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

TARGET_DB_URL = "postgresql+asyncpg://postgres@localhost:5432/test_fpp"


def _verify_isolated_test_db(url: str) -> None:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    db_name = parts.path.lstrip("/").lower()
    if host not in ("localhost", "127.0.0.1", "::1") or db_name != "test_fpp":
        raise RuntimeError(f"Refusing E2E harness against non-isolated DB: {host}/{db_name}")


def main() -> int:
    os.environ["DATABASE_URL"] = TARGET_DB_URL
    os.environ["APP_ENV"] = "test"
    os.environ["DEBUG"] = "true"
    os.environ["E2E_TEST"] = "1"
    os.environ["SCHEDULER_ENABLED"] = "false"
    _verify_isolated_test_db(os.environ["DATABASE_URL"])

    from sqlalchemy import delete

    from app.core.database import get_session
    from app.core.security import hash_password
    from app.models.base import (
        AssociationRequest,
        AuditLog,
        Department,
        IpContributor,
        IpRecord,
        Notification,
        User,
    )

    tag = uuid.uuid4().hex[:8]
    password = f"RemE2E!{secrets.token_hex(6)}"
    dept_a = f"e2e-da-{tag}"
    dept_b = f"e2e-db-{tag}"
    faca_id = f"e2e-faca-{tag}"
    facb_id = f"e2e-facb-{tag}"
    hoda_id = f"e2e-hoda-{tag}"
    adm_id = f"e2e-adm-{tag}"
    assoc_rec_id = f"e2e-arec-{tag}"
    grant_rec_id = f"e2e-grec-{tag}"

    ctx_payload = {
        "apiUrl": "http://127.0.0.1:18099/api/v1",
        "frontendUrl": "http://127.0.0.1:15173",
        "password": password,
        "accounts": {
            "faca": {"email": f"{faca_id}@faculty.edu", "id": faca_id},
            "facb": {"email": f"{facb_id}@faculty.edu", "id": facb_id},
            "hoda": {"email": f"{hoda_id}@faculty.edu", "id": hoda_id},
            "admin": {"email": f"{adm_id}@faculty.edu", "id": adm_id},
        },
        "records": {
            "assocRecordId": assoc_rec_id,
            "grantRecordId": grant_rec_id,
        },
    }

    def _seed():
        pw_hash = hash_password(password)
        with get_session() as db:
            db.add(Department(id=dept_a, name=f"E2E Dept A {tag}", code=f"E2A{tag}", is_active=True))
            db.add(Department(id=dept_b, name=f"E2E Dept B {tag}", code=f"E2B{tag}", is_active=True))
            db.flush()
            for uid, role, dept in (
                (faca_id, "faculty", dept_a),
                (facb_id, "faculty", dept_b),
                (hoda_id, "hod_admin", dept_a),
                (adm_id, "super_admin", None),
            ):
                db.add(User(
                    id=uid, email=f"{uid}@faculty.edu", official_email=f"{uid}@faculty.edu",
                    full_name=uid.upper(), password_hash=pw_hash, role=role,
                    faculty_id=uid, department_id=dept, is_active=True, status="active",
                ))
            db.add(IpRecord(
                id=assoc_rec_id, ip_type="PATENT", patent_number=f"E2E-ASSOC-{tag}",
                title=f"E2E Association Patent {tag}", verification_status="VERIFICATION_REQUIRED",
                processing_status="COMPLETED", workflow_state="FACULTY_ASSOCIATION_PENDING",
                uploader_id=faca_id, department_id=dept_a,
            ))
            db.add(IpContributor(
                id=f"e2e-c1-{tag}", ip_record_id=assoc_rec_id, user_id=faca_id,
                name=faca_id.upper(), contributor_type="INTERNAL_FACULTY",
                is_external=False, department=dept_a, match_status="CONFIRMED_INTERNAL",
            ))
            db.add(IpContributor(
                id=f"e2e-c2-{tag}", ip_record_id=assoc_rec_id, user_id=facb_id,
                name=facb_id.upper(), contributor_type="INTERNAL_FACULTY",
                is_external=False, department=dept_b, match_status="CONFIRMED_INTERNAL",
            ))
            db.add(IpRecord(
                id=grant_rec_id, ip_type="PATENT", patent_number=f"E2E-GRANT-{tag}",
                title=f"E2E Ready Grant Patent {tag}", verification_status="VERIFIED",
                processing_status="COMPLETED", workflow_state="FACULTY_ASSOCIATION_COMPLETE",
                uploader_id=faca_id, department_id=dept_a,
            ))
            db.commit()

    def _cleanup():
        with get_session() as db:
            db.execute(delete(Notification).where(Notification.user_id.like("e2e-%")))
            db.execute(delete(AuditLog).where(AuditLog.actor_id.like("e2e-%") | AuditLog.target_id.like("e2e-%")))
            db.execute(delete(AssociationRequest).where(AssociationRequest.ip_record_id.like("e2e-%")))
            db.execute(delete(IpContributor).where(IpContributor.ip_record_id.like("e2e-%")))
            db.execute(delete(IpRecord).where(IpRecord.id.like("e2e-%")))
            db.execute(delete(User).where(User.id.like("e2e-%")))
            db.execute(delete(Department).where(Department.id.like("e2e-%")))
            db.commit()

    _cleanup()
    _seed()
    tmp_ctx = Path(tempfile.gettempdir()) / f"fpp_remediation_e2e_{tag}.json"
    tmp_ctx.write_text(json.dumps(ctx_payload), encoding="utf-8")

    be_log = open(Path(tempfile.gettempdir()) / f"fpp_rem_be_{tag}.log", "w", encoding="utf-8")
    fe_log = open(Path(tempfile.gettempdir()) / f"fpp_rem_fe_{tag}.log", "w", encoding="utf-8")
    be_env = os.environ.copy()
    be_env["CORS_ORIGINS"] = '["http://127.0.0.1:15173","http://localhost:15173"]'
    be_env["FRONTEND_URL"] = "http://127.0.0.1:15173"
    be_proc = subprocess.Popen(
        [
            str(BACKEND_DIR / ".venv" / "Scripts" / "python.exe"),
            "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "18099",
        ],
        cwd=str(BACKEND_DIR),
        env=be_env,
        stdout=be_log,
        stderr=subprocess.STDOUT,
    )

    fe_env = os.environ.copy()
    fe_env["VITE_API_BASE_URL"] = "http://127.0.0.1:18099/api/v1"
    fe_proc = subprocess.Popen(
        ["cmd.exe", "/c", "npx", "vite", "--host", "127.0.0.1", "--port", "15173", "--strictPort"],
        cwd=str(FRONTEND_DIR),
        env=fe_env,
        stdout=fe_log,
        stderr=subprocess.STDOUT,
    )

    try:
        for url in ("http://127.0.0.1:18099/healthz", "http://127.0.0.1:15173/login"):
            ok = False
            for _ in range(80):
                try:
                    with urllib.request.urlopen(url, timeout=1.0) as r:
                        if r.status == 200:
                            ok = True
                            break
                except Exception:
                    time.sleep(0.25)
            if not ok:
                raise RuntimeError(f"Service did not become ready at {url}")

        pw_env = os.environ.copy()
        pw_env["REMEDIATION_FRONTEND_URL"] = "http://127.0.0.1:15173"
        pw_env["REMEDIATION_CTX_FILE"] = str(tmp_ctx)
        res = subprocess.run(
            ["cmd.exe", "/c", "npx", "playwright", "test", "-c", "playwright-remediation.config.ts"],
            cwd=str(FRONTEND_DIR),
            env=pw_env,
        )
        return res.returncode
    finally:
        for proc in (fe_proc, be_proc):
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            else:
                proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
        for fh in (be_log, fe_log):
            fh.close()
        if tmp_ctx.exists():
            tmp_ctx.unlink(missing_ok=True)
        for p in (Path(tempfile.gettempdir()) / f"fpp_rem_be_{tag}.log", Path(tempfile.gettempdir()) / f"fpp_rem_fe_{tag}.log"):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        _cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
