"""Comprehensive Phase 2 & Phase 5 tests:
1. All 14 Standardized PDF & Excel (.xlsx) Export verification scenarios against PostgreSQL
2. Cross-format PDF vs XLSX content parity, OOXML Excel structure & PDF multi-page Chrome checks
3. Phase 2 OCR Grant Date disambiguation, bare-year non-fabrication, and canonical DB department attribution
"""
from __future__ import annotations

import asyncio
import datetime as dt
import io
import uuid
import xml.etree.ElementTree as ET
import zipfile

import fitz
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.core.config import app_settings
from app.core.database import get_async_session_context, get_session
from app.core.security import generate_jwt_token, hash_password
from app.main import app
from app.models.base import Department, IpContributor, IpRecord, User
from app.services.extraction import StructuredExtractionService, normalize_date
from app.workers.orchestrator_task import _create_contributors, _update_ip_record_from_agents

TAG = uuid.uuid4().hex[:8]


def _tok(sub: str, role: str, dept_id: str | None = None) -> str:
    return generate_jwt_token(
        sub,
        app_settings.secret_key,
        app_settings.jwt_algorithm,
        minutes=30,
        email=f"{sub}@example.test",
        role=role,
        faculty_id=sub,
        department_id=dept_id or "",
        full_name=sub,
    )


def _h(client: TestClient, tok: str) -> dict[str, str]:
    csrf = client.cookies.get("csrf_token") or "exp-csrf"
    client.cookies.set("csrf_token", csrf)
    return {"Authorization": f"Bearer {tok}", "X-CSRF-Token": csrf}


def _parse_xlsx_rows(xlsx_bytes: bytes) -> tuple[list[str], list[list[dict[str, str | None]]], ET.Element]:
    ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(io.BytesIO(xlsx_bytes)) as zf:
        names = set(zf.namelist())
        assert "[Content_Types].xml" in names
        assert "xl/styles.xml" in names
        assert "xl/workbook.xml" in names
        assert "xl/worksheets/sheet1.xml" in names
        sheet_xml = zf.read("xl/worksheets/sheet1.xml")
    root = ET.fromstring(sheet_xml)
    rows_el = root.findall(".//s:sheetData/s:row", ns)
    headers = [c.findtext(".//s:t", default="", namespaces=ns) for c in rows_el[0].findall("s:c", ns)]
    parsed_rows: list[list[dict[str, str | None]]] = []
    for r_el in rows_el[1:]:
        row_cells = []
        for c_el in r_el.findall("s:c", ns):
            v = c_el.findtext("s:v", default=None, namespaces=ns)
            t_val = c_el.findtext(".//s:t", default=None, namespaces=ns)
            row_cells.append({
                "type": c_el.attrib.get("t"),
                "style": c_el.attrib.get("s"),
                "v": v,
                "text": t_val,
            })
        parsed_rows.append(row_cells)
    return headers, parsed_rows, root


# ---------------------------------------------------------------------------
# Phase 2 OCR Date & Extraction Accuracy Tests
# ---------------------------------------------------------------------------

def test_phase2_indian_patent_certificate_date_disambiguation_and_no_bare_year_fabrication():
    svc = StructuredExtractionService()

    # Case A: Term phrasing ("20 years from 10/01/2020") + (45) Date of Publication of Patent Grant
    doc_a = (
        "INTELLECTUAL PROPERTY INDIA\n"
        "Patent No. : 540123\n"
        "Application No. : 202041001234\n"
        "Title of Invention : Edge Neural Compression Accelerator\n"
        "Inventor(s) : Dr. Kavitha Nair, Prof. Vikramaditya Rao\n"
        "Date of Filing : 10/01/2020\n"
        "(43) Date of Publication of Application : 15/07/2021\n"
        "(45) Date of Publication of Patent Grant : 24/11/2024\n"
        "Granted for the term of 20 years from 10th day of January 2020.\n"
    )
    res_a = svc.extract_from_text(doc_a, ip_type="PATENT")
    nf_a = res_a["normalized_fields"]
    assert nf_a["filing_date"][0]["value"] == dt.date(2020, 1, 10)
    assert nf_a["published_date"][0]["value"] == dt.date(2021, 7, 15)
    assert nf_a["grant_date"][0]["value"] == dt.date(2024, 11, 24)
    assert nf_a["patent_number"][0]["value"] == "540123"

    # Case B: Indian Certificate sealed phrase ("Dated this 5th day of February, 2025")
    doc_b = (
        "CERTIFICATE OF PATENT\n"
        "Patent No. 551100\n"
        "Title: Automated Microgrid Relay\n"
        "Date of Filing: 02-03-2021\n"
        "Dated this 5th day of February, 2025\n"
    )
    res_b = svc.extract_from_text(doc_b, ip_type="PATENT")
    nf_b = res_b["normalized_fields"]
    assert nf_b["filing_date"][0]["value"] == dt.date(2021, 3, 2)
    assert nf_b["grant_date"][0]["value"] == dt.date(2025, 2, 5)

    # Case C: Missing / bare-year / out-of-range grant date MUST NOT fabricate a date or year integer
    doc_c = (
        "Patent No. 559999\n"
        "Title: Partial Patent Certificate\n"
        "Date of Grant: 2024\n"
    )
    res_c = svc.extract_from_text(doc_c, ip_type="PATENT")
    assert "grant_date" not in res_c["normalized_fields"]
    assert normalize_date("31/12/1800") is None
    assert normalize_date("15/08/2199") is None


def test_phase2_canonical_db_department_attribution_and_granted_immutability():
    d_cse = f"p2-cse-{TAG}"
    d_ece = f"p2-ece-{TAG}"
    u_fac = f"p2-fac-{TAG}"
    rec_granted = f"p2-rec-g-{TAG}"
    rec_normal = f"p2-rec-n-{TAG}"

    async def _setup():
        async with get_async_session_context() as db:
            db.add(Department(id=d_cse, name=f"Computer Science & Engineering {TAG}", code=f"CSE{TAG}", is_active=True))
            db.add(Department(id=d_ece, name=f"Electronics & Communication {TAG}", code=f"ECE{TAG}", is_active=True))
            db.add(User(
                id=u_fac, email=f"{u_fac}@example.test", full_name="Dr. Meera Krishnan",
                password_hash=hash_password("secret123"), role="faculty",
                faculty_id=u_fac, department_id=d_cse, is_active=True, status="active",
            ))
            db.add(IpRecord(
                id=rec_granted, ip_type="PATENT", patent_number=f"G-{TAG}",
                title="Immutable Granted Title", workflow_state="GRANTED",
                verification_status="VERIFIED", processing_status="COMPLETED",
                grant_date=dt.date(2024, 6, 15), uploader_id=u_fac, department_id=d_cse,
            ))
            db.add(IpRecord(
                id=rec_normal, ip_type="PATENT", patent_number=f"N-{TAG}",
                title="Canonical Dept Test", workflow_state="UPLOADED",
                verification_status="UNVERIFIED", processing_status="PROCESSING",
                uploader_id=u_fac, department_id=d_cse,
            ))
            await db.commit()

    async def _cleanup():
        async with get_async_session_context() as db:
            await db.execute(delete(IpContributor).where(IpContributor.ip_record_id.in_([rec_granted, rec_normal])))
            await db.execute(delete(IpRecord).where(IpRecord.id.in_([rec_granted, rec_normal])))
            await db.execute(delete(User).where(User.id == u_fac))
            await db.execute(delete(Department).where(Department.id.in_([d_cse, d_ece])))
            await db.commit()

    class _FakeOrchResult:
        def __init__(self, outputs):
            self.agent_outputs = outputs

    asyncio.run(_setup())
    try:
        sess = get_session()
        try:
            g_row = sess.execute(select(IpRecord).where(IpRecord.id == rec_granted)).scalar_one()
            fake_overwrite = _FakeOrchResult([
                {
                    "agent_name": "OCRExtractionAgent",
                    "confidence": 0.9,
                    "extracted_data": {
                        "title": "OCR Overwritten Wrong Title",
                        "grant_date": "2020-01-01",
                    },
                }
            ])
            _update_ip_record_from_agents(g_row, fake_overwrite)
            assert g_row.title == "Immutable Granted Title"
            assert g_row.grant_date == dt.date(2024, 6, 15)

            n_row = sess.execute(select(IpRecord).where(IpRecord.id == rec_normal)).scalar_one()
            fake_contrib_result = _FakeOrchResult([
                {
                    "agent_name": "OCRExtractionAgent",
                    "extracted_data": {
                        "inventors": "Dr. Meera Krishnan, Dr. External Scientist",
                        "department": "Wrong Guessed Dept",
                    },
                },
                {
                    "agent_name": "FacultyIdentityResolutionAgent",
                    "extracted_data": {
                        "resolved_entities": [
                            {
                                "id": u_fac,
                                "name": "Dr. Meera Krishnan",
                                "query_name": "Dr. Meera Krishnan",
                                "confidence": 0.96,
                                "is_external": False,
                            },
                            {
                                "id": None,
                                "name": "Dr. External Scientist",
                                "query_name": "Dr. External Scientist",
                                "confidence": 0.0,
                                "is_external": True,
                            },
                        ]
                    },
                },
            ])
            _create_contributors(n_row, fake_contrib_result)
        finally:
            sess.close()

        async def _verify_db():
            async with get_async_session_context() as db:
                rows = (
                    await db.execute(
                        select(IpContributor)
                        .where(IpContributor.ip_record_id == rec_normal)
                        .order_by(IpContributor.contributor_order.asc())
                    )
                ).scalars().all()
                assert len(rows) == 2
                # Internal contributor MUST have canonical DB department name, NOT OCR guess
                assert rows[0].user_id == u_fac
                assert rows[0].department == f"Computer Science & Engineering {TAG}"
                # External contributor MUST have department=None
                assert rows[1].is_external is True
                assert rows[1].department is None

        asyncio.run(_verify_db())
    finally:
        asyncio.run(_cleanup())


# ---------------------------------------------------------------------------
# Phase 5: Complete 14-Scenario Export Verification Suite (PDF + XLSX)
# ---------------------------------------------------------------------------

def test_phase5_all_14_export_scenarios_pdf_and_xlsx():
    d_cse = f"e5-cse-{TAG}"
    d_ece = f"e5-ece-{TAG}"
    d_mech = f"e5-mech-{TAG}"

    adm_id = f"e5-adm-{TAG}"
    hod_cse_id = f"e5-hodc-{TAG}"
    fac_cse_1 = f"e5-fc1-{TAG}"
    fac_cse_2 = f"e5-fc2-{TAG}"
    fac_ece_1 = f"e5-fe1-{TAG}"
    fac_mech_1 = f"e5-fm1-{TAG}"

    dept_cse_name = f"CSE_{TAG}"
    dept_ece_name = f"ECE_{TAG}"
    dept_mech_name = f"MECH_{TAG}"

    created_rec_ids: list[str] = []

    async def _setup():
        async with get_async_session_context() as db:
            db.add_all([
                Department(id=d_cse, name=dept_cse_name, code=f"C{TAG[:4]}", is_active=True),
                Department(id=d_ece, name=dept_ece_name, code=f"E{TAG[:4]}", is_active=True),
                Department(id=d_mech, name=dept_mech_name, code=f"M{TAG[:4]}", is_active=True),
            ])
            db.add_all([
                User(id=adm_id, email=f"{adm_id}@example.test", full_name="Super Admin Export", password_hash=hash_password("secret123"), role="super_admin", faculty_id=adm_id, is_active=True, status="active"),
                User(id=hod_cse_id, email=f"{hod_cse_id}@example.test", full_name="HOD CSE Export", password_hash=hash_password("secret123"), role="hod_admin", faculty_id=hod_cse_id, department_id=d_cse, is_active=True, status="active"),
                User(id=fac_cse_1, email=f"{fac_cse_1}@example.test", full_name=f"Dr. Arun Kumar {TAG}", password_hash=hash_password("secret123"), role="faculty", faculty_id=fac_cse_1, department_id=d_cse, is_active=True, status="active"),
                User(id=fac_cse_2, email=f"{fac_cse_2}@example.test", full_name=f"Prof. Divya Subramanian {TAG}", password_hash=hash_password("secret123"), role="faculty", faculty_id=fac_cse_2, department_id=d_cse, is_active=True, status="active"),
                User(id=fac_ece_1, email=f"{fac_ece_1}@example.test", full_name=f"Dr. Priya Sundaram {TAG}", password_hash=hash_password("secret123"), role="faculty", faculty_id=fac_ece_1, department_id=d_ece, is_active=True, status="active"),
                User(id=fac_mech_1, email=f"{fac_mech_1}@example.test", full_name=f"Prof. Thiruvengadam Balasubramanian {TAG}", password_hash=hash_password("secret123"), role="faculty", faculty_id=fac_mech_1, department_id=d_mech, is_active=True, status="active"),
            ])

            # Case 1 / 3: Single author, CSE
            r1 = f"e5-r1-{TAG}"
            # Case 4 / 6 / 9: Multi-author mixed CSE + External + missing grant date
            r2 = f"e5-r2-{TAG}"
            # Case 5 / 7 / 8: Multi-dept (CSE + ECE + MECH long name) + VERY long patent title + real grant date
            r3 = f"e5-r3-{TAG}"
            # ECE-only record (must be excluded from HOD CSE scoped export)
            r4 = f"e5-r4-{TAG}"
            created_rec_ids.extend([r1, r2, r3, r4])

            db.add_all([
                IpRecord(id=r1, ip_type="PATENT", patent_number=f"PAT-001-{TAG}", title=f"Single Author Patent {TAG}", grant_date=dt.date(2024, 3, 18), uploader_id=fac_cse_1, department_id=d_cse, workflow_state="GRANTED", verification_status="VERIFIED", processing_status="COMPLETED"),
                IpRecord(id=r2, ip_type="PATENT", patent_number=f"PAT-002-{TAG}", title=f"Mixed Team Pending Grant {TAG}", grant_date=None, uploader_id=fac_cse_1, department_id=d_cse, workflow_state="VERIFIED", verification_status="VERIFIED", processing_status="COMPLETED"),
                IpRecord(id=r3, ip_type="PATENT", patent_number=f"PAT-003-{TAG}", title=f"Autonomous Fault-Tolerant Distributed Microgrid Voltage Stabilization and Harmonics Mitigation System With Adaptive IoT Telemetry {TAG}", grant_date=dt.date(2025, 1, 9), uploader_id=fac_cse_1, department_id=d_cse, workflow_state="GRANTED", verification_status="VERIFIED", processing_status="COMPLETED"),
                IpRecord(id=r4, ip_type="PATENT", patent_number=f"PAT-004-{TAG}", title=f"ECE Isolated Antenna Patent {TAG}", grant_date=dt.date(2023, 12, 1), uploader_id=fac_ece_1, department_id=d_ece, workflow_state="GRANTED", verification_status="VERIFIED", processing_status="COMPLETED"),
            ])
            db.add_all([
                IpContributor(id=str(uuid.uuid4()), ip_record_id=r1, user_id=fac_cse_1, name=f"Dr. Arun Kumar {TAG}", department="Stale OCR Guess", contributor_type="INTERNAL_FACULTY", match_status="CONFIRMED_INTERNAL", is_external=False, author_position=1, contributor_order=0),
                IpContributor(id=str(uuid.uuid4()), ip_record_id=r2, user_id=fac_cse_1, name=f"Dr. Arun Kumar {TAG}", contributor_type="INTERNAL_FACULTY", match_status="CONFIRMED_INTERNAL", is_external=False, author_position=1, contributor_order=0),
                IpContributor(id=str(uuid.uuid4()), ip_record_id=r2, user_id=fac_cse_2, name=f"Prof. Divya Subramanian {TAG}", contributor_type="INTERNAL_FACULTY", match_status="CONFIRMED_INTERNAL", is_external=False, author_position=2, contributor_order=1),
                IpContributor(id=str(uuid.uuid4()), ip_record_id=r2, user_id=None, name=f"John External {TAG}", department="Should Be Ignored", contributor_type="EXTERNAL", match_status="CONFIRMED_EXTERNAL", is_external=True, author_position=3, contributor_order=2),
                IpContributor(id=str(uuid.uuid4()), ip_record_id=r3, user_id=fac_cse_1, name=f"Dr. Arun Kumar {TAG}", contributor_type="INTERNAL_FACULTY", match_status="CONFIRMED_INTERNAL", is_external=False, author_position=1, contributor_order=0),
                IpContributor(id=str(uuid.uuid4()), ip_record_id=r3, user_id=fac_ece_1, name=f"Dr. Priya Sundaram {TAG}", contributor_type="INTERNAL_FACULTY", match_status="CONFIRMED_INTERNAL", is_external=False, author_position=2, contributor_order=1),
                IpContributor(id=str(uuid.uuid4()), ip_record_id=r3, user_id=fac_mech_1, name=f"Prof. Thiruvengadam Balasubramanian {TAG}", contributor_type="INTERNAL_FACULTY", match_status="CONFIRMED_INTERNAL", is_external=False, author_position=3, contributor_order=2),
                IpContributor(id=str(uuid.uuid4()), ip_record_id=r4, user_id=fac_ece_1, name=f"Dr. Priya Sundaram {TAG}", contributor_type="INTERNAL_FACULTY", match_status="CONFIRMED_INTERNAL", is_external=False, author_position=1, contributor_order=0),
            ])

            # Case 10: Add 42 more records for large multi-page PDF pagination + XLSX auto-filter verification
            bulk_recs = []
            bulk_contribs = []
            for idx in range(5, 47):
                rid = f"e5-bulk-{idx:02d}-{TAG}"
                created_rec_ids.append(rid)
                bulk_recs.append(
                    IpRecord(
                        id=rid,
                        ip_type="PATENT",
                        patent_number=f"BULK-{idx:03d}-{TAG}",
                        title=f"Large Dataset Export Verification Patent #{idx} ({TAG})",
                        grant_date=dt.date(2024, 5, (idx % 28) + 1),
                        uploader_id=fac_cse_1,
                        department_id=d_cse,
                        workflow_state="GRANTED",
                        verification_status="VERIFIED",
                        processing_status="COMPLETED",
                    )
                )
                bulk_contribs.append(
                    IpContributor(
                        id=str(uuid.uuid4()),
                        ip_record_id=rid,
                        user_id=fac_cse_1,
                        name=f"Dr. Arun Kumar {TAG}",
                        contributor_type="INTERNAL_FACULTY",
                        match_status="CONFIRMED_INTERNAL",
                        is_external=False,
                        author_position=1,
                        contributor_order=0,
                    )
                )
            db.add_all(bulk_recs)
            db.add_all(bulk_contribs)
            await db.commit()

    async def _cleanup():
        async with get_async_session_context() as db:
            await db.execute(delete(IpContributor).where(IpContributor.ip_record_id.in_(created_rec_ids)))
            await db.execute(delete(IpRecord).where(IpRecord.id.in_(created_rec_ids)))
            await db.execute(delete(User).where(User.id.in_([adm_id, hod_cse_id, fac_cse_1, fac_cse_2, fac_ece_1, fac_mech_1])))
            await db.execute(delete(Department).where(Department.id.in_([d_cse, d_ece, d_mech])))
            await db.commit()

    asyncio.run(_setup())
    try:
        with TestClient(app) as client:
            adm_h = _h(client, _tok(adm_id, "super_admin"))
            hod_h = _h(client, _tok(hod_cse_id, "hod_admin", d_cse))
            fac_h = _h(client, _tok(fac_cse_1, "faculty", d_cse))

            # Case 13a: Unsupported formats rejected with 422
            for bad_fmt in ("csv", "json", "docx", "txt"):
                assert client.post(f"/api/v1/exports/?format={bad_fmt}", json={}, headers=adm_h).status_code == 422

            # Case 13b: Unauthenticated (with CSRF header) rejected with 401
            assert client.post(
                "/api/v1/exports/?format=pdf",
                json={"filters": {"query": TAG}},
                headers={"X-CSRF-Token": client.cookies.get("csrf_token") or "exp-csrf"},
            ).status_code == 401

            # Case 1: Single patent record (query matches PAT-001)
            single_pdf_job = client.post("/api/v1/exports/?format=pdf", json={"filters": {"query": f"PAT-001-{TAG}"}}, headers=adm_h)
            single_xls_job = client.post("/api/v1/exports/?format=excel", json={"filters": {"query": f"PAT-001-{TAG}"}}, headers=adm_h)
            assert single_pdf_job.status_code == 202 and single_xls_job.status_code == 202
            s_pdf = client.get(f"/api/v1/exports/{single_pdf_job.json()['job_id']}/download", headers=adm_h).content
            s_xls = client.get(f"/api/v1/exports/{single_xls_job.json()['job_id']}/download", headers=adm_h).content
            hdrs, xls_rows, _ = _parse_xlsx_rows(s_xls)
            assert hdrs == ["S.No", "Patent Title", "Patent Number", "Grant Date", "Authors Name & Department"]
            assert len(xls_rows) == 1
            assert f"Dr. Arun Kumar {TAG} \u2013 {dept_cse_name}" in (xls_rows[0][4]["text"] or "")
            assert "Stale OCR Guess" not in (xls_rows[0][4]["text"] or "")

            # Case 2, 4, 5, 6, 7, 8, 9, 10, 14: Large multi-record PDF & XLSX across all TAG records
            all_pdf_job = client.post("/api/v1/exports/?format=pdf", json={"filters": {"query": TAG}}, headers=adm_h)
            all_xls_job = client.post("/api/v1/exports/?format=excel", json={"filters": {"query": TAG}}, headers=adm_h)
            dl_pdf = client.get(f"/api/v1/exports/{all_pdf_job.json()['job_id']}/download", headers=adm_h)
            dl_xls = client.get(f"/api/v1/exports/{all_xls_job.json()['job_id']}/download", headers=adm_h)
            assert dl_pdf.headers.get("content-type", "").startswith("application/pdf")
            assert dl_xls.headers.get("content-type", "").startswith("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

            # Case 13c: Faculty cannot download Admin export -> 403
            assert client.get(f"/api/v1/exports/{all_pdf_job.json()['job_id']}/download", headers=fac_h).status_code == 403

            _, all_xls_rows, xls_root = _parse_xlsx_rows(dl_xls.content)
            assert len(all_xls_rows) == 46  # r1..r4 + 42 bulk records
            ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
            pane = xls_root.find(".//s:pane", ns)
            assert pane is not None and pane.attrib.get("state") == "frozen"
            assert xls_root.find(".//s:autoFilter", ns).attrib.get("ref") == "A1:E47"

            # Verify Case 6 (external without fabricated internal dept) & Case 9 (missing grant date empty in XLSX)
            by_pat = {(r[2]["text"] or ""): r for r in all_xls_rows}
            r2_row = by_pat[f"PAT-002-{TAG}"]
            assert r2_row[3]["v"] is None and (r2_row[3]["text"] or "") == ""
            r2_auth = r2_row[4]["text"] or ""
            assert f"John External {TAG} (External)" in r2_auth
            assert "Should Be Ignored" not in r2_auth
            assert f"Prof. Divya Subramanian {TAG} \u2013 {dept_cse_name}" in r2_auth

            r3_row = by_pat[f"PAT-003-{TAG}"]
            r3_auth = r3_row[4]["text"] or ""
            assert dept_cse_name in r3_auth and dept_ece_name in r3_auth and dept_mech_name in r3_auth
            # Real numeric Excel date for 2025-01-09
            assert r3_row[3]["type"] is None
            assert r3_row[3]["v"] == str((dt.date(2025, 1, 9) - dt.date(1899, 12, 30)).days)

            # Inspect multi-page PDF structure + content parity
            pdf_doc = fitz.open(stream=dl_pdf.content, filetype="pdf")
            try:
                assert pdf_doc.page_count >= 2
                full_pdf_text = ""
                for p_i in range(pdf_doc.page_count):
                    ptxt = pdf_doc[p_i].get_text()
                    assert "Patent Title" in ptxt
                    assert "Authors Name & Department" in ptxt
                    assert f"Page {p_i + 1} of {pdf_doc.page_count}" in ptxt
                    full_pdf_text += "\n" + ptxt
                assert "Total Records: 46" in pdf_doc[0].get_text()
                # Case 14 parity: every patent number & author group in XLSX appears in PDF
                assert f"PAT-001-{TAG}" in full_pdf_text
                assert f"PAT-002-{TAG}" in full_pdf_text
                assert f"PAT-003-{TAG}" in full_pdf_text
                assert f"PAT-004-{TAG}" in full_pdf_text
                assert "09-01-2025" in full_pdf_text
                assert f"John External {TAG} (External)" in full_pdf_text
                assert "Should Be Ignored" not in full_pdf_text
            finally:
                pdf_doc.close()

            # Case 12: Department-filtered / HOD-scoped export excludes ECE-only PAT-004
            hod_exp = client.post("/api/v1/exports/?format=excel", json={"filters": {"query": TAG, "department_id": d_ece}}, headers=hod_h)
            hod_xls = client.get(f"/api/v1/exports/{hod_exp.json()['job_id']}/download", headers=hod_h).content
            _, hod_rows, _ = _parse_xlsx_rows(hod_xls)
            hod_pats = {r[2]["text"] for r in hod_rows}
            assert f"PAT-004-{TAG}" not in hod_pats
            assert f"PAT-001-{TAG}" in hod_pats and f"PAT-003-{TAG}" in hod_pats

            # Case 11: Empty dataset handling
            empty_pdf_job = client.post("/api/v1/exports/?format=pdf", json={"filters": {"query": f"NO-MATCH-{TAG}"}}, headers=adm_h)
            empty_xls_job = client.post("/api/v1/exports/?format=excel", json={"filters": {"query": f"NO-MATCH-{TAG}"}}, headers=adm_h)
            e_pdf = client.get(f"/api/v1/exports/{empty_pdf_job.json()['job_id']}/download", headers=adm_h).content
            e_xls = client.get(f"/api/v1/exports/{empty_xls_job.json()['job_id']}/download", headers=adm_h).content
            e_hdrs, e_rows, _ = _parse_xlsx_rows(e_xls)
            assert e_hdrs == ["S.No", "Patent Title", "Patent Number", "Grant Date", "Authors Name & Department"]
            assert e_rows == []
            ed = fitz.open(stream=e_pdf, filetype="pdf")
            try:
                assert ed.page_count == 1
                assert "No patent records match" in ed[0].get_text()
            finally:
                ed.close()
    finally:
        asyncio.run(_cleanup())
