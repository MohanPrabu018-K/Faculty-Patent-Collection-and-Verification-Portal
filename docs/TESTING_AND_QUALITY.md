# Testing & Quality Assurance

Consolidated test suites, safety guards, real-world OCR benchmark methodology/results, export audits, and known quality boundaries ([README](../README.md) | [Architecture](ARCHITECTURE.md)).

---

## 1. Automated Database & Host Safety Guards

1. **Pytest Localhost Guard (`backend/tests/conftest.py`):** Aborts `pytest` immediately if resolved `DATABASE_URL` points to a non-local host (protecting Neon production), unless `ALLOW_REMOTE_TEST_DB=1` is explicitly set.
2. **Staging Guard (`scripts/staging/guard.py`):** Reads only `STAGING_DATABASE_URL`, blocks production host markers (`neon.tech`, `onrender.com`, `render.com`, `supabase.*`, `*.amazonaws.com`, `azure.com`) before any allowlist, and restricts staging API probes via `STAGING_CONFIRM=1`.
3. **Playwright Guards (`frontend/tests-staging/guard.ts`, `frontend/src/testing/legacyGuard.ts`):** Refuses `faculty-patent-collection-and-verification-portal.pages.dev` and `faculty-patent-portal-api.onrender.com`, and pins `VITE_API_BASE_URL` cleanly inside local dev servers.

---

## 2. How to Run All Verification Suites

### Backend (`test_fpp`)
```powershell
$env:DATABASE_URL='postgresql+asyncpg://postgres@localhost:5432/test_fpp'
$env:APP_ENV='test'
$env:TESSERACT_CMD='C:\Program Files\Tesseract-OCR\tesseract.exe'
.\backend\.venv\Scripts\python.exe -m pytest backend/tests -q --tb=short
```

### Frontend (`frontend/`)
```powershell
cd frontend
npx tsc --noEmit
npx vitest run --maxWorkers=4
npm run build
```

### Isolated Cross-Browser Playwright E2E (`test_fpp`)
```powershell
.\backend\.venv\Scripts\python.exe scripts/run_remediation_e2e.py
```
Starts disposable backend (`127.0.0.1:18099`) and Vite UI (`127.0.0.1:15173`) against `test_fpp`, executes tests across Chromium, Firefox, and WebKit, and deletes synthetic `e2e-rem-*` rows in `finally`. *(Full `frontend/tests-staging/` A–F rule matrix requires provisioned staging data via `scripts/staging/provision_staging.py` and `--workers=1`.)*

---

## 3. Measured Verification Baselines

| Suite / Audit | Scope & Target | Measured Result |
|---|---|---|
| **Backend `pytest`** | Full regression + Phase 1–4 security/concurrency/OCR/OTP/GDrive suites on `test_fpp` (`alembic=013`) | **`583 passed, 0 failed, 0 skipped`** (`2` framework deprecation warnings, `571.50s` / `0:09:31`) |
| **Frontend `tsc --noEmit` + Vitest + Build** | TypeScript + component/API/security tests + Vite production bundle | `tsc` clean (`0` errors); **`20 files / 145 passed`** (`npx vitest run --maxWorkers=4`, `87.09s`; unconstrained 20-worker spawn hit Windows timeout); `vite build` clean (`1,999` modules, `3.05s`) |
| **Playwright Cross-Browser E2E** | Login font/perf + Upload -> Assoc -> Read-Only HOD -> Admin Grant (`chromium`, `firefox`, `webkit`) | **`6 passed (1.6m)`** (`chromium` `1116ms` DCL, `firefox` `3345ms`, `webkit` `668ms`; `0` console/page errors, `0` external fonts, `scrollOverflow=0`) |
| **DB Isolation Verified (`localhost`)** | Post-test verification across isolated test & frozen staging DBs | `test_fpp: alembic=013, users=20, ip_record=5, leftover_e2e=0`; `faculty_portal_staging` untouched (`alembic=011, users=10, ip_record=8`) |
| **Staging Guard & A–F Rule Matrix** | `scripts/staging/` guard tests + `frontend/tests-staging/` (`A1–F5`) | `42 passed` guard tests; `33/33 passed` staging scenarios on isolated staging stack |
| **Live Multi-Process Grant & Assoc Races** | Concurrent `uvicorn` OS processes + barrier (`SELECT FOR UPDATE` + `uq_assoc_live_pair_per_record`) | Deterministic `{200, 422}` on double-grant; `[201, 409]` on association races |

*(Always execute Phase 5 suites against isolated `test_fpp` prior to creating a release tag or push.)*

---

## 4. Real-World 40-Document Patent OCR & Extraction Benchmark

Evaluated deterministically without CAPTCHA bypasses (`iprsearch.ipindia.gov.in` excluded) or WIPO TOU scraping (`patentscope.wipo.int` excluded) via [`scripts/evaluate_ocr_benchmark.py`](../scripts/evaluate_ocr_benchmark.py) over genuine public sources:
- **Original 30-Document Multi-Jurisdiction Manifest (`docs/ocr_benchmark/manifest.json`):** `12` Indian u/s 11A journal publications (`49_2026_part1.pdf`), `3` Indian Section 43(2) tabular grant-register pages (`49_2026_part3.pdf`), `5` EP B1 specs, `3` scanned WIPO/PCT WO A1 apps, `6` US granted patents, `1` US A1 application.
- **Expanded 10-Document Indian Granted Patent Certificate Manifest (`docs/ocr_benchmark/indian_grants_manifest.json`):** Authentic Rule 74 Certificates & grant letters (`IN_GRANT_01..10`) from CSIR CBRI, Annamalai University, NIT Durgapur, NITK Surathkal, and Bhavans.

### Split-Category Accuracy (Zero Category Blending — Baseline vs. Remediated)

| Category (`N`) | Metric | Baseline | Post-Fix |
|---|---|---:|---:|
| **Indian Granted Patent Certificates (`10`)** | Grant Date (Exact) | `8/10` | **`10/10 (100.0%)`** |
| | Patent Number (Exact — fixed `8/10` URL QR overwrites) | `1/10` | **`10/10 (100.0%)`** |
| | Application No. / Filing Date | `8/10` | **`9/10 (90.0%)`** |
| | Title (`exact`) | `0/10` | **`8/10 (80.0%)`** |
| | Inventors (`IN-GRANT-07..10`) / No Patentee Leak (`01..06`) | `0/4` / `6/6` | **`4/4` (`8/8`, `100%`) / `6/6`** |
| **Indian Application Publications (`12`)** | Title (`exact`) / App No. / Filing `(22)` / Pub `(43)` | `9/12`, `12/12`, `11/12`, `12/12` | **`12/12` across all four** |
| | Non-Grant `NONE_OK` (`pat_fp` / `grant_fp`) | `12/12` (`0`/`0`) | **`12/12` (`0`/`0`)** |
| | Inventors (`docs exact`, `TP/FP/FN`, P / R) | `9/12`, `32/1/11` | **`10/12`, `41/1/2` (`97.6%` P / `95.3%` R)** |
| **Indian Tabular Grant Register (`3`)** | Ambiguity Suppression (`SUPPRESSED_OK`) | `0/3` | **`3/3 (100.0%)`** |
| **European Granted Patents (`5`)** | Grant Date / Patent No. / Filing / Title Norm / Inventors | `0/5`, `0/5`, `3/5`, `0/5`, `0/9` | **`5/5` all metrics (`9/9` inv, `100%`)** |
| **WIPO / PCT Scanned Apps (`3`)** | Title Norm / Filing / Non-Grant `NONE_OK` / Inventors | `0/3`, `2/3`, `3/3 (3 pat_fp)`, `0/6` | **`3/3`, `3/3`, `3/3 (0 FP)`, `5/6` (`1` FP)** |
| **US Granted Patents (`6`)** | Grant Date / Patent No. / Filing / Title Norm / Inventors | `0/6` .. | **`6/6`, `6/6`, `4/6`, `3/6`, `25/26` (`100%` P)** |
| **US Application Publication (`1`)** | Title Norm / Non-Grant `NONE_OK` / Inventors | `0/1`, `1 pat_fp`, `0/4` | **`1/1`, `1/1 (0 FP)`, `3/1/1` (`4/4` sem.)** |

- **Benchmark Total Runtime:** `30`-doc suite dropped from `1529.93s` to **`342.58s`** (`5.23s` median); `10`-doc Indian grant suite ran in **`112.10s`** (`9.00s` median).

---

## 5. Controlled DB Mapping & Standardized Export Audits

- **Department Mapping:** Internal faculty always persist `Department.name` from PostgreSQL `User.department_id`, ignoring OCR strings; `is_external=True` persists `department=None` and renders `(External)`; ambiguous candidates flag `AMBIGUOUS_INTERNAL` / `PROBABLE_INTERNAL`.
- **Export Quality (`24`-row multi-dept/null-date + `0`-row empty reports on `test_fpp`):**
  - Visually verified rendered A4 landscape PDF pages (`842x595 pt`): repeating `#1E3A8A` headers, crisp `-` hyphens (zero `·` middle-dots), wrapped long titles/authors, centered `-` for null grant dates, `Page X of Y`, zero clipping/overlap.
  - Verified OOXML `.xlsx` structure (`Patents Report` sheet, valid `xl/styles.xml`, frozen header `ySplit="1"`, `autoFilter A1:E25`, numeric Excel serial dates `dd-mm-yyyy`, `inlineStr` XSS/formula safety, `0` merged data cells) and `100%` row-for-row PDF↔XLSX parity.

---

## 6. Known Boundaries & Unresolved OCR Limitations

- **Historical USPTO Scanned Embedded OCR (`GP-01..03`, `GP-05`):** Pre-2003 USPTO Courier OCR wrappers contain source character drops (`BOLOGICALLY`, `ANT-GRAVITY LLUSION`) intentionally preserved rather than overriding page layout and risking `(45)` grant-date loss (`GP-03`). Unreadable inventor garble (`"they SNSSR CA"` in `GP-05`) is suppressed rather than hallucinated.
- **Noisy/Column-Split Certificates:** `IN-GRANT-01` fragmented 2-column embedded text misses `title`; `IN-GRANT-06` retains one `_` guilloche watermark artifact in `title` and omits corrupted `93/11/2021` filing date; pre-2024 Indian Rule 74 certificates omit personal inventors cleanly (`0` Patentee leakage) and rely on human association/journal review.
- **Minor Extraction Edge Cases:** `INT-07` (`WO2021000001A1`) leaks `Sollingergasse 25 Tiir 5` street text; `INT-08` (`WO2022123456A1`) misses co-inventor #4 (`Jay M. Jennen`) located past `(74)`; `IN-11` misses `"R.C., Ajay Krishna"` at `250 DPI`; `IN-12` reads `"Gouray"` from a `200-DPI` glyph bitmap.
- **Legacy Root Classification Evaluation (`test_classification_eval.py`):** Baseline `90.9% (30/33)` with 1 design→patent edge case (`Design Application` + `Application No.`).

---

## 7. Benchmark Dataset GitHub Sizing & Reproducibility Policy

All `47` collected benchmark PDFs + `6` JSON manifests/results total **`142.95 MB`** (`47` PDFs = **`142.25 MB`**; largest single PDF `49_2026_part1.pdf` = `30.54 MB`). To keep GitHub clones lean without breaking `pytest` or benchmark reproducibility:

| Location | Count | Total MB | Max Single PDF | Repository Policy |
|---|---:|---:|---:|---|
| `docs/ocr_benchmark/*.json` | 6 | `0.70 MB` | — | **Committed / Staged** (ground-truth manifests & baseline/post-fix results) |
| `sources/google_patents/` (`WO2022123456A1`, `EP1000000B1`, `US8000000B2`) | 3 | `4.29 MB` | `2.25 MB` | **Committed / Staged** (directly read by `test_real_world_ocr_and_dept_audit.py`) |
| `sources/google_patents/` (remaining 17 PDFs) | 17 | `39.33 MB` | `13.74 MB` | **Kept Local / Untracked** (re-downloadable from public URLs in `manifest.json`) |
| `dataset/` (`IN_01..15` sliced journal pages) | 15 | `32.59 MB` | `10.70 MB` | **Kept Local / Untracked** (optional Git LFS; slices reproducible from IPO Journal) |
| `dataset/indian_grants/` (`IN_GRANT_01..10`) | 10 | `26.18 MB` | `13.63 MB` | **Kept Local / Untracked** (official URLs documented in `indian_grants_manifest.json`) |
| `sources/ipo_journal/` (`49_2026_part1.pdf`, `49_2026_part3.pdf`) | 2 | `39.85 MB` | `30.54 MB` | **Kept Local / Untracked** (full weekly IPO journals excluded from Git history) |

---

## 8. Final QA Controls & Release Readiness Summary

- **Final QA Controls Verified:**
  - **`GRANTED` Immutability:** HTTP endpoints (`409 RECORD_TERMINAL` / `422 GRANT_ALREADY_GRANTED`) + worker/pipeline short-circuits (`test_phase3_granted_record_immutable_in_orchestrator_workers`, covering `_update_ip_record_from_agents`, `_persist_orchestrator_result`, `run_document_pipeline`, and `requeue_stuck_pipelines`).
  - **External Contributor Protection:** `is_external=True` contributors are blocked from manual and automated association requests (`422 EXTERNAL_CONTRIBUTOR_FORBIDDEN`, zero notifications/requests; `test_phase4_external_contributor_blocked_from_association_requests`).
  - **HOD Strictly Read-Only & Super Admin Grant:** HOD mutation attempts return `403`; grant stays transactional (`SELECT ... FOR UPDATE`) and atomic with audit logging.
  - **OCR Title-Bleed Filter:** Generic extracted-title bleed suppression verified by `test_phase2_generalized_st9_title_bleed_filter` (`WO2022123456A1`, `EP1000000B1`, `US8000000B2`).
  - **Resend OTP & Google Drive Preservation:** Resend 6-digit OTP (`013`) verified by `test_password_reset.py` and `LoginPage.reset.test.tsx`; Google Drive OAuth scripts and tests (`test_setup_google_drive.py` `15/15`, `test_gdrive_storage.py`, `test_storage_service.py`) preserved intact.
- **Documentation & Git Hygiene Verdict:** **READY FOR COMMIT** — `82` scattered Markdown files consolidated into **`5`** canonical docs (`0` broken links), `.env`/`backend/.env`/secrets excluded, unused env keys cleaned (`JWT_SECRET`, `OLLAMA_*`, `CLAMAV_HOST`, `BREVO_API`, `RESEND_FROM_EMAIL`). Hosted production deployment remains contingent on the operator prerequisites in [Deployment & Operations](DEPLOYMENT_AND_OPERATIONS.md).
