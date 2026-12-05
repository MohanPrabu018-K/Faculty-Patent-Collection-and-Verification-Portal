"""Regression & controlled audit tests for:
1. Part 7: Authoritative DB department mapping (single/multi-dept internal, external, similar names, unresolved, missing department_id)
2. Part 8: Grant date deep audit (filing/priority/pub/grant/certificate disambiguation + IST timezone parity)
3. Part 10: Real-world WIPO ST.9 (54)/(75)/(72)/(45) & Indian Patent Office OCR/extraction fixes
"""
from __future__ import annotations

import asyncio
import datetime as dt
import io
import uuid
import zipfile
from types import SimpleNamespace

import fitz
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.core.config import app_settings
from app.core.database import get_async_session_context, get_session
from app.core.security import generate_jwt_token, hash_password
from app.main import app
from app.models.base import Department, IpContributor, IpRecord, User
from app.services.extraction import StructuredExtractionService, normalize_date, normalize_patent_number
from app.services.identity_resolution import IdentityResolutionService
from app.workers.orchestrator_task import _create_contributors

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
    csrf = client.cookies.get("csrf_token") or "audit-csrf"
    client.cookies.set("csrf_token", csrf)
    return {"Authorization": f"Bearer {tok}", "X-CSRF-Token": csrf}


# ---------------------------------------------------------------------------
# Part 10: Real-World WIPO ST.9 / USPTO / EPO / IP India Extraction Fixes
# ---------------------------------------------------------------------------

def test_part10_real_world_us_ep_wo_in_extraction_fixes():
    svc = StructuredExtractionService()

    # 1. Multiline IP India title + sentinel (86) 01/01/1900 + messy (72) scanned column interleave
    in_text = (
        "(12) PATENT APPLICATION PUBLICATION\n"
        "(21) Application No.202531107225 A\n"
        "(19) INDIA\n"
        "(22) Date of filing of Application :05/1 1/2025\n"
        "(43) Publication Date : 04/12/2026\n"
        "(54) Title of the invention : SYSTEM FOR CONSTRAINT-GOVERNED\n"
        "PROFIT MARGIN OPTIMIZATION\n"
        "(51) International classification :G06Q 30/02\n"
        "(31) Priority Document No :NA 1)DHAR BHOWMICK, Gourav\n"
        "(86) International Application No\n"
        "Filing Date 01/01/1900\n"
        "(72)Name of Inventor =\n"
        "CO8K5/09, | 1)Prof. (Dr. ) Rama Ranjan Bhattacharjee\n"
        "NA 2)2. Dr. Lopamudra Bhattacharjee\n"
        "(32) Priority Date :NA 3)Ms. Sangita Sen\n"
        "4)NAIDU, Janardhan\n"
        "G7) Abstract :\n"
        "An invention."
    )
    res_in = svc.extract_from_text(in_text, ip_type="PATENT")
    nf_in = res_in["normalized_fields"]
    assert nf_in["title"][0]["value"] == "SYSTEM FOR CONSTRAINT-GOVERNED PROFIT MARGIN OPTIMIZATION"
    assert nf_in["application_number"][0]["value"] == "202531107225"
    assert nf_in["filing_date"][0]["value"] == dt.date(2025, 11, 5)
    assert "grant_date" not in nf_in
    assert "patent_number" not in nf_in
    invs_in = nf_in["inventors"][0]["value"]
    assert len(invs_in) == 4 and any("NAIDU" in x for x in invs_in)

    # 2. Historical USPTO grouped header + terminal asterisk date + semicolon inventors with cities
    us_hist = (
        "United States Patent (19)\n"
        "Jackson et al.\n"
        "54\n"
        "(75)\n"
        "(73)\n"
        "(21)\n"
        "(56)\n"
        "METHOD AND MEANS FOR CREATING\n"
        "ANTI-GRAVITY ILLUSION\n"
        "Inventors: Michael J. Jackson, Los Angeles; Michael L. Bush; Dennis Tompkins, both of Hollywood, Calif.\n"
        "Assignee: Triumph International, Inc., Los Angeles, Calif.\n"
        "11)\n"
        "5,255,452\n"
        "45)\n"
        "Oct. 26, 1993\n"
    )
    res_us = svc.extract_from_text(us_hist, ip_type="PATENT")
    nf_us = res_us["normalized_fields"]
    assert nf_us["patent_number"][0]["value"] == "US5255452A"
    assert nf_us["title"][0]["value"] == "METHOD AND MEANS FOR CREATING ANTI-GRAVITY ILLUSION"
    assert nf_us["grant_date"][0]["value"] == dt.date(1993, 10, 26)
    assert nf_us["inventors"][0]["value"] == ["Michael J. Jackson", "Michael L. Bush", "Dennis Tompkins"]

    # 3. Modern USPTO B2 with terminal disclaimer asterisk & spaced punctuation + US zero-pad normalization
    assert normalize_patent_number("US010093965B2") == "US10093965B2"
    assert normalize_patent_number("EP003123456B1") == "EP3123456B1"
    assert normalize_date("* Aug. 16, 2011") == dt.date(2011, 8, 16)
    assert normalize_date("Oct . 9 , 2018") == dt.date(2018, 10, 9)
    assert normalize_date("01/01/1900") is None

    # 4. German-primary European Grant EP B1
    ep_de = (
        "EUROPÄISCHE PATENTSCHRIFT\n"
        "(11)\nEP 1 234 567 B1\n"
        "(45) Veröffentlichungstag und Bekanntmachung des Hinweises auf die Patenterteilung:\n11.04.2007\n"
        "(21) Anmeldenummer: 02003250.4\n"
        "(22) Anmeldetag: 21.02.2002\n"
        "(54) Füllstoff auf der Basis von partikulärem Komposit\n"
        "Filling material based on particulate composite\n"
        "Matériau de remplissage à base d'un composite particulaire\n"
        "(43) Veröffentlichungstag der Anmeldung: 28.08.2002\n"
        "(72) Erfinder:\n• Vogel, Karin 9487 Gamprin (LI)\n• Neubert, Roland 6800 Feldkirch (AT)\n"
    )
    res_ep = svc.extract_from_text(ep_de, ip_type="PATENT")
    nf_ep = res_ep["normalized_fields"]
    assert nf_ep["patent_number"][0]["value"] == "EP1234567B1"
    assert nf_ep["grant_date"][0]["value"] == dt.date(2007, 4, 11)
    assert nf_ep["filing_date"][0]["value"] == dt.date(2002, 2, 21)
    assert nf_ep["title"][0]["value"] == "Filling material based on particulate composite"
    assert nf_ep["inventors"][0]["value"] == ["Karin Vogel", "Roland Neubert"]

    # 5. Published US application A1 MUST NOT populate patent_number or grant_date
    us_app = (
        "(12) Patent Application Publication\n"
        "(10) Pub. No.: US 2020/0123456 A1\n"
        "(43) Pub. Date: Apr. 23, 2020\n"
        "(54) SYSTEM FOR CONVERSION OF CRUDE OIL\n"
        "(72) Inventors: Mohammed Saeed AL-GHAMDI, Dammam (SA); Bader BAHAMMAM, Dammam (SA)\n"
        "(21) Appl. No.: 16/555,799\n"
        "(22) Filed: Aug. 29, 2019\n"
    )
    res_app = svc.extract_from_text(us_app, ip_type="PATENT", qr_data="US20200123456A1")
    nf_app = res_app["normalized_fields"]
    assert "patent_number" not in nf_app
    assert "grant_date" not in nf_app
    assert nf_app["publication_number"][0]["value"] == "US20200123456A1"
    assert nf_app["application_number"][0]["value"] == "16/555799"
    assert nf_app["filing_date"][0]["value"] == dt.date(2019, 8, 29)


# ---------------------------------------------------------------------------
# Part 7: Controlled Authoritative Database Department Mapping Suite
# ---------------------------------------------------------------------------

def test_part7_controlled_department_mapping_all_scenarios():
    d_cse = f"p7-cse-{TAG}"
    d_ece = f"p7-ece-{TAG}"
    u_cse = f"p7-ucse-{TAG}"
    u_ece = f"p7-uece-{TAG}"
    u_nodept = f"p7-und-{TAG}"
    u_sim1 = f"p7-sim1-{TAG}"
    u_sim2 = f"p7-sim2-{TAG}"
    u_adm = f"p7-adm-{TAG}"
    rec_multi = f"p7-rmul-{TAG}"
    rec_ambig = f"p7-ramb-{TAG}"

    async def _setup():
        async with get_async_session_context() as db:
            db.add_all([
                Department(id=d_cse, name=f"CSE {TAG}", code=f"PC{TAG[:4]}", is_active=True),
                Department(id=d_ece, name=f"ECE {TAG}", code=f"PE{TAG[:4]}", is_active=True),
            ])
            db.add_all([
                User(id=u_adm, email=f"{u_adm}@example.test", full_name="Part7 Admin", password_hash=hash_password("secret123"), role="super_admin", faculty_id=u_adm, is_active=True, status="active"),
                User(id=u_cse, email=f"{u_cse}@example.test", full_name=f"Dr. Kavitha Subramanian {TAG}", password_hash=hash_password("secret123"), role="faculty", faculty_id=u_cse, department_id=d_cse, is_active=True, status="active"),
                User(id=u_ece, email=f"{u_ece}@example.test", full_name=f"Dr. Arvind Narayanan {TAG}", password_hash=hash_password("secret123"), role="faculty", faculty_id=u_ece, department_id=d_ece, is_active=True, status="active"),
                # Internal faculty with missing department_id -> must NOT invent department from title keywords!
                User(id=u_nodept, email=f"{u_nodept}@example.test", full_name=f"Dr. Senthil Nathan {TAG}", password_hash=hash_password("secret123"), role="faculty", faculty_id=u_nodept, department_id=None, is_active=True, status="active"),
                # Similar names in same DB to test ambiguity detection
                User(id=u_sim1, email=f"{u_sim1}@example.test", full_name=f"Dr. Ashwin Kumar {TAG}", password_hash=hash_password("secret123"), role="faculty", faculty_id=u_sim1, department_id=d_cse, is_active=True, status="active"),
                User(id=u_sim2, email=f"{u_sim2}@example.test", full_name=f"Dr. Ashwini Kumar {TAG}", password_hash=hash_password("secret123"), role="faculty", faculty_id=u_sim2, department_id=d_ece, is_active=True, status="active"),
            ])
            db.add_all([
                IpRecord(
                    id=rec_multi, ip_type="PATENT", patent_number=f"P7-MUL-{TAG}",
                    title=f"Microgrid Smart Sensor Array {TAG}", grant_date=dt.date(2025, 2, 10),
                    uploader_id=u_cse, department_id=d_cse,
                    workflow_state="GRANTED", verification_status="VERIFIED", processing_status="COMPLETED",
                ),
                IpRecord(
                    id=rec_ambig, ip_type="PATENT", patent_number=f"P7-AMB-{TAG}",
                    title=f"Ambiguous Identity Check {TAG}", grant_date=None,
                    uploader_id=u_cse, department_id=d_cse,
                    workflow_state="IDENTITY_REVIEW", verification_status="UNVERIFIED", processing_status="COMPLETED",
                ),
            ])
            await db.commit()

    async def _cleanup():
        async with get_async_session_context() as db:
            await db.execute(delete(IpContributor).where(IpContributor.ip_record_id.in_([rec_multi, rec_ambig])))
            await db.execute(delete(IpRecord).where(IpRecord.id.in_([rec_multi, rec_ambig])))
            await db.execute(delete(User).where(User.id.in_([u_adm, u_cse, u_ece, u_nodept, u_sim1, u_sim2])))
            await db.execute(delete(Department).where(Department.id.in_([d_cse, d_ece])))
            await db.commit()

    asyncio.run(_setup())
    try:
        # 1. Verify IdentityResolutionService detects similar-name ambiguity and unresolved identities
        async def _check_ir():
            svc = IdentityResolutionService()
            sim_res = await svc.resolve_identity(extracted_name=f"Dr. Ashwin K {TAG}")
            assert sim_res.match_status in {"AMBIGUOUS_INTERNAL", "PROBABLE_INTERNAL"}
            assert sim_res.requires_human_review is True
            ext_res = await svc.resolve_identity(extracted_name=f"Completely Unrelated Foreign Scientist {TAG}")
            assert ext_res.best_match is None
            assert ext_res.match_status == "CONFIRMED_EXTERNAL"

        asyncio.run(_check_ir())

        # 2. Persist multi-dept + missing-dept + external + unresolved contributors through _create_contributors
        fake_res_multi = SimpleNamespace(
            agent_outputs=[
                {
                    "agent_name": "OCRExtractionAgent",
                    "extracted_data": {
                        "inventors": ", ".join([
                            f"Dr. Kavitha Subramanian {TAG}",
                            f"Dr. Arvind Narayanan {TAG}",
                            f"Dr. Senthil Nathan {TAG}",
                            f"Foreign Collaborator {TAG}",
                        ]),
                        "contributor_department": "Wrong OCR Mechanical Guess",
                    },
                },
                {
                    "agent_name": "FacultyIdentityResolutionAgent",
                    "extracted_data": {
                        "resolved_entities": [
                            {"id": u_cse, "name": f"Dr. Kavitha Subramanian {TAG}", "confidence": 0.97, "is_external": False},
                            {"id": u_ece, "name": f"Dr. Arvind Narayanan {TAG}", "confidence": 0.96, "is_external": False},
                            {"id": u_nodept, "name": f"Dr. Senthil Nathan {TAG}", "confidence": 0.95, "is_external": False},
                            {"id": None, "name": f"Foreign Collaborator {TAG}", "confidence": 0.0, "is_external": True},
                        ]
                    },
                },
            ]
        )
        fake_res_ambig = SimpleNamespace(
            agent_outputs=[
                {
                    "agent_name": "OCRExtractionAgent",
                    "extracted_data": {
                        "inventors": f"Dr. Ashwin K {TAG}",
                        "contributor_department": "EEE Guessed",
                    },
                },
                {
                    "agent_name": "FacultyIdentityResolutionAgent",
                    "extracted_data": {
                        "resolved_entities": [
                            {"id": None, "name": f"Dr. Ashwin K {TAG}", "confidence": 0.65, "match_status": "AMBIGUOUS_INTERNAL", "is_external": False},
                        ]
                    },
                },
            ]
        )

        sync_db = get_session()
        try:
            _create_contributors(sync_db.get(IpRecord, rec_multi), fake_res_multi)
            _create_contributors(sync_db.get(IpRecord, rec_ambig), fake_res_ambig)
        finally:
            sync_db.close()

        # 3. Verify DB rows, API responses, and Excel/PDF exports preserve canonical DB departments ONLY
        with TestClient(app) as client:
            adm_h = _h(client, _tok(u_adm, "super_admin"))
            fac_h = _h(client, _tok(u_cse, "faculty", d_cse))

            # Faculty status & admin detail serialize canonical DB departments cleanly
            st = client.get(f"/api/v1/faculty/{rec_multi}/status", headers=fac_h).json()
            depts_by_name = {c["name"]: c["department"] for c in st["contributors"]}
            assert depts_by_name[f"Dr. Kavitha Subramanian {TAG}"] == f"CSE {TAG}"
            assert depts_by_name[f"Dr. Arvind Narayanan {TAG}"] == f"ECE {TAG}"
            assert depts_by_name[f"Dr. Senthil Nathan {TAG}"] is None  # missing dept stays None, not guessed!
            assert depts_by_name[f"Foreign Collaborator {TAG}"] is None

            # Ambiguous contributor is flagged & has no guessed internal department
            st_amb = client.get(f"/api/v1/faculty/{rec_ambig}/status", headers=fac_h).json()
            assert len(st_amb["contributors"]) == 1
            assert st_amb["contributors"][0]["user_id"] is None
            assert st_amb["contributors"][0]["department"] is None

            # Verify exported XLSX uses canonical DB depts & marks external without fabricated dept
            exp_x = client.post("/api/v1/exports/?format=excel", json={"filters": {"query": f"P7-MUL-{TAG}"}}, headers=adm_h)
            assert exp_x.status_code == 202
            xls_bytes = client.get(f"/api/v1/exports/{exp_x.json()['job_id']}/download", headers=adm_h).content
            with zipfile.ZipFile(io.BytesIO(xls_bytes)) as zf:
                sheet = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
            assert f"Dr. Kavitha Subramanian {TAG} \u2013 CSE {TAG}" in sheet
            assert f"Dr. Arvind Narayanan {TAG} \u2013 ECE {TAG}" in sheet
            assert f"Foreign Collaborator {TAG} (External)" in sheet
            assert "Wrong OCR Mechanical Guess" not in sheet
            assert "EEE Guessed" not in sheet
    finally:
        asyncio.run(_cleanup())


# ---------------------------------------------------------------------------
# Phase 1-4 Regression Tests: Manifest Consistency, Indian Grants, Phase 3 OCR, PDF/XLSX Parity
# ---------------------------------------------------------------------------

def test_phase1_manifest_ground_truth_and_none_ok_semantics():
    import json
    from pathlib import Path
    import sys

    root = Path(__file__).resolve().parents[2]
    scripts_dir = str(root / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from evaluate_ocr_benchmark import evaluate_suite, validate_manifest_entries

    m_path = root / "docs" / "ocr_benchmark" / "manifest.json"
    ig_path = root / "docs" / "ocr_benchmark" / "indian_grants_manifest.json"
    manifest = json.loads(m_path.read_text(encoding="utf-8"))
    validate_manifest_entries(manifest)

    # Specifically verify IN-01..IN-12 never conflate filing_date or publication_date with grant_date
    in_apps = [e for e in manifest if e["dataset_id"].startswith("IN-") and e["document_category"] == "APPLICATION_PUBLICATION_NO_GRANT"]
    assert len(in_apps) == 12
    for entry in in_apps:
        assert entry["is_granted"] is False
        assert entry["actual_grant_date"] is None
        assert entry["patent_number"] is None
        assert entry["filing_date"]
        assert entry["publication_date"] == "2026-12-04"
        assert entry["filing_date"] != entry["publication_date"]

    # Verify IN-13..15 tabular grant registers are NEVER grouped as ungranted NONE_OK
    post_path = root / "docs" / "ocr_benchmark" / "post_fix_results.json"
    summary = evaluate_suite(m_path, post_path)
    assert "IN_APPLICATION_PUBLICATION" in summary["by_category"]
    assert "IN_TABULAR_GRANT_REGISTER" in summary["by_category"]
    assert summary["by_category"]["IN_APPLICATION_PUBLICATION"]["nongrant_none_ok"] == "12/12"
    assert summary["by_category"]["IN_TABULAR_GRANT_REGISTER"]["tabular_suppressed_ok"] == "3/3"

    if ig_path.exists():
        ig_manifest = json.loads(ig_path.read_text(encoding="utf-8"))
        validate_manifest_entries(ig_manifest)
        assert len(ig_manifest) >= 5


def test_phase2_indian_rule74_certificates_qr_url_guard_and_phase3_fixes():
    svc = StructuredExtractionService()

    # 1. URL QR code MUST NOT overwrite patent_number on Rule 74 Certificates
    assert normalize_patent_number("https://iprsearch.ipindia.gov.in/RQStatus/PatentCertificatePDF.aspx?AppNo=MjAy&FullPath=LV.pdf") is None
    rule74_text = (
        "The Patent Office, Government Of India\n"
        "Patent Certificate\n"
        "(Rule 74 of The Patents Rules)\n"
        "Patent No.\n:\n584481\n"
        "Application No.\n:\n202441076845\n"
        "Date of Filing\n:\n10/10/2024\n"
        "Patentee\n:\nNational Institute of Technology Karnataka\n"
        "Name of Inventor(s)\n:\n1.Varun Menon O 2.Sreevalsa Kolathayar\n"
        "It is hereby certified that a patent has been granted to the patentee for an invention entitled A Device for Slope\n"
        "Vulnerability and Land-Slide Assessment (S-VALSA) as disclosed in the above mentioned application for\n"
        "the term of 20 years.\n"
        "Date of Grant\n:\n23/03/2026\n"
    )
    res_r74 = svc.extract_from_text(
        rule74_text,
        ip_type="PATENT",
        qr_data="https://iprsearch.ipindia.gov.in/RQStatus/PatentCertificatePDF.aspx?AppNo=MjAy&FullPath=-PatentCertificate23-03-2026.pdf",
    )
    nf_r74 = res_r74["normalized_fields"]
    assert nf_r74["patent_number"][0]["value"] == "584481"
    assert nf_r74["application_number"][0]["value"] == "202441076845"
    assert nf_r74["filing_date"][0]["value"] == dt.date(2024, 10, 10)
    assert nf_r74["grant_date"][0]["value"] == dt.date(2026, 3, 23)
    assert nf_r74["title"][0]["value"] == "A Device for Slope Vulnerability and Land-Slide Assessment (S-VALSA)"
    assert nf_r74["inventors"][0]["value"] == ["Varun Menon O", "Sreevalsa Kolathayar"]

    # 2. Pre-2024 Indian Grant Letter + Certificate disambiguates Grant Date from Register recordal date
    letter_text = (
        "GOVERNMENT OF INDIA\nPATENT OFFICE\nNo. 216750\nDated the:24/03/2008\n"
        "REF :- Patent No.216750 (35/DEL/2000), Dated 18/01/2000 Granted On Dated 19/03/2008\n"
        "This is to state that a patent has been granted and recorded in the Register of Patents on the 24/03/2008.\n"
        "It is hereby certified that a patent has been granted to the patentee for an\n"
        "invention entitled \"A PROCESS FOR PRODUCTION REACTIVE SILICA\" as disclosed in the * above mentioned application.\n"
    )
    nf_let = svc.extract_from_text(letter_text, ip_type="PATENT")["normalized_fields"]
    assert nf_let["patent_number"][0]["value"] == "216750"
    assert nf_let["application_number"][0]["value"] == "35/DEL/2000"
    assert nf_let["filing_date"][0]["value"] == dt.date(2000, 1, 18)
    assert nf_let["grant_date"][0]["value"] == dt.date(2008, 3, 19)
    assert nf_let["title"][0]["value"] == "A PROCESS FOR PRODUCTION REACTIVE SILICA"
    assert "inventors" not in nf_let  # institutional Patentee never leaked into inventors

    # 3. Phase 3 fixes: EP single-surname flip, WIPO address skip, blank-line title wrap, garbled inventor drop
    st9_multi = (
        "(12) INTERNATIONAL APPLICATION PUBLISHED UNDER THE PATENT COOPERATION TREATY (PCT)\n"
        "(10) International Publication Number WO 2022/123456 A1\n"
        "(21) International Application Number: PCT/IB2021/061454\n"
        "(22) International Filing Date: 08 December 2021 (08.12.2021)\n"
        "(54) Title: A SYSTEM BETWEEN SERVER AND COMPUTERIZED\n\nDEVICE\n\nA PHONE CALL DIAGRAM 105\n"
        "(72) Inventors: Kosman, Wilhelmus Jacobus Maria, 6562 DA Groesbeek (NL).\n"
    )
    nf_st9 = svc.extract_from_text(st9_multi, ip_type="PATENT")["normalized_fields"]
    assert nf_st9["title"][0]["value"] == "A SYSTEM BETWEEN SERVER AND COMPUTERIZED DEVICE"
    assert nf_st9["inventors"][0]["value"] == ["Wilhelmus Jacobus Maria Kosman"]

    us_garble = (
        "(12) United States Patent\n(10) Patent No.: US 8,000,000 B2\n(45) Date of Patent: * Aug. 16, 2011\n"
        "(54) VISUAL PROSTHESIS\n"
        "(75) Inventors: they SNSSR CA (US); Kelly H. McClure, Simi Valley, CA (US); Arup Roy, Valencia, CA (US)\n"
    )
    nf_usg = svc.extract_from_text(us_garble, ip_type="PATENT")["normalized_fields"]
    assert nf_usg["inventors"][0]["value"] == ["Kelly H. McClure", "Arup Roy"]


def test_phase4_export_pdf_xlsx_parity_and_ooxml_structure():
    from app.services.export_renderers import ExportRecordRow, render_pdf, render_xlsx

    rows = [
        ExportRecordRow(
            s_no=1,
            title="Long Standardized Title Verification With Wrap & Special Punctuation – Audit #1",
            patent_number="584481",
            grant_date=dt.date(2026, 3, 23),
            authors=["Varun Menon O – Civil Engineering", "External Co-Author (External)"],
        ),
        ExportRecordRow(
            s_no=2,
            title="Ungranted Published Record Verification",
            patent_number="",
            grant_date=None,
            authors=["Anamika Gogoi – Electronics"],
        ),
    ]
    pdf_bytes = render_pdf(rows, metadata={"scope": "Phase 4 Regression"})
    xls_bytes = render_xlsx(rows, metadata={"scope": "Phase 4 Regression"})

    pdf_doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        assert pdf_doc.page_count == 1
        assert pdf_doc[0].rect.width > pdf_doc[0].rect.height  # A4 Landscape
        ptxt = pdf_doc[0].get_text()
        assert "584481" in ptxt and "23-03-2026" in ptxt and "·" not in ptxt
        assert "Page 1 of 1" in ptxt
    finally:
        pdf_doc.close()

    with zipfile.ZipFile(io.BytesIO(xls_bytes)) as zf:
        sheet = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
        assert 'state="frozen"' in sheet
        assert "<autoFilter" in sheet
        assert "584481" in sheet
        assert "External Co-Author (External)" in sheet


def test_phase2_generalized_st9_title_bleed_filter():
    """Verify ST.9 inventor parsing excludes title column bleed without hardcoded literals."""
    from pathlib import Path
    from app.services.canonical import normalize_canonical_data
    from app.services.extraction import StructuredExtractionService
    from app.services.ocr_pipeline import process_document

    svc = StructuredExtractionService()

    # 1. Arbitrary uppercase title bleeding into (72) must be filtered cleanly
    bleed_sample = (
        "(54) QUANTUM PHOTONIC ROUTING ENGINE\n"
        "(72) Inventors: QUANTUM PHOTONIC\n"
        "SMITH, Alice, Boulder, CO (US);\n"
        "ROUTING ENGINE\n"
        "DOE, John, Waterloo (CA)\n"
        "(73) Assignee: Example University\n"
    )
    nf_bleed = svc.extract_from_text(bleed_sample, ip_type="PATENT")["normalized_fields"]
    assert nf_bleed["title"][0]["value"] == "QUANTUM PHOTONIC ROUTING ENGINE"
    assert nf_bleed["inventors"][0]["value"] == ["Alice Smith", "John Doe"]

    # 2. Legitimate inventors whose surnames share words with the title are never filtered
    overlap_sample = (
        "(54) SOLAR CELL ARRAY\n"
        "(72) Inventors: SOLAR, Maya (US); CELL, Rohan (IN)\n"
        "(73) Assignee: Example Labs\n"
    )
    nf_overlap = svc.extract_from_text(overlap_sample, ip_type="PATENT")["normalized_fields"]
    assert nf_overlap["inventors"][0]["value"] == ["Maya Solar", "Rohan Cell"]

    # 3. Real benchmark PDFs: INT-08 cover page + INT-01 + GP-05
    wo_path = Path("docs/ocr_benchmark/sources/google_patents/WO2022123456A1.pdf")
    ep_path = Path("docs/ocr_benchmark/sources/google_patents/EP1000000B1.pdf")
    us_path = Path("docs/ocr_benchmark/sources/google_patents/US8000000B2.pdf")

    wo_doc = fitz.open(wo_path)
    wo_p1 = fitz.open()
    try:
        wo_p1.insert_pdf(wo_doc, from_page=0, to_page=0)
        wo_p1_bytes = wo_p1.tobytes()
    finally:
        wo_p1.close()
        wo_doc.close()

    res_wo = process_document(wo_p1_bytes, "WO2022123456A1_p1.pdf")
    cd_wo = normalize_canonical_data(
        svc.extract_from_text(res_wo.ocr.text, ip_type="PATENT")["normalized_fields"]
    )
    assert cd_wo["title"] == "BARRIER ASSEMBLY FOR SOLAR CELLS"
    assert cd_wo["filing_date"] == dt.date(2021, 12, 8)
    assert cd_wo.get("patent_number") is None
    assert cd_wo["inventors"] == ["Joseph D. Rule", "Daniel M. Pierpont", "Mark D. Weigel"]

    res_ep = process_document(ep_path.read_bytes(), ep_path.name)
    cd_ep = normalize_canonical_data(
        svc.extract_from_text(res_ep.ocr.text, ip_type="PATENT")["normalized_fields"]
    )
    assert cd_ep["patent_number"] == "EP1000000B1"
    assert cd_ep["inventors"] == ["Wilhelmus Jacobus Maria Kosman"]

    res_us = process_document(us_path.read_bytes(), us_path.name)
    cd_us = normalize_canonical_data(
        svc.extract_from_text(res_us.ocr.text, ip_type="PATENT")["normalized_fields"]
    )
    assert cd_us["patent_number"] == "US8000000B2"
    assert cd_us["inventors"] == ["Kelly H. McClure", "Arup Roy"]
