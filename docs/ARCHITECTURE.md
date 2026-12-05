# System Architecture

Reference architecture for the **Faculty Patent Collection & Verification Portal (FPP)** (`README` companion: see [README](../README.md)).

---

## 1. High-Level Topology & Runtime Stack

- **Frontend (`frontend/`):** React 19, TypeScript, Vite 8 (`vite.config.ts`), React Router DOM (`src/app/App.tsx`, `src/app/AppShell.tsx`), TanStack React Query (`staleTime: 30s`, `retry: 1`, tab-visibility-aware notification polling), React Hook Form + Zod, and `src/api/client.ts` (cookie + Bearer fallback with single-flight `refreshPromise` deduplication). System UI font stack in `src/styles.css` (zero external Google Fonts requests; CSP `style-src`/`font-src 'self'`).
- **Backend (`backend/`):** FastAPI (`app/main.py`), Pydantic v2 (`app/core/config.py`), SQLAlchemy 2.0 (`asyncpg` for async HTTP handlers; synchronous `psycopg2` session for `BackgroundTasks` worker persistence), Alembic (`alembic.ini` at repo root), `structlog`, and `APScheduler` (`app/services/scheduler.py`).
- **API Surface:** `backend/app/api/` exposes modular routers (`auth`, `admin`, `faculty`, `hod`, `uploads`, `ip_records`, `associations`, `verification`, `conflicts`, `duplicates`, `notifications_audit`, `search_analytics_exports`) plus `/healthz`, `/readyz`, and `/metrics`. *(Five legacy superseded modules `audit.py`, `search.py`, `exports.py`, `analytics.py`, `notifications.py` are kept cleanly; `exports.py` mirrors the scoped PDF/Excel contract.)*

---

## 2. Database Architecture & Alembic Migration Chain

- **24 Tables:** 23 ORM models in `backend/app/models/base.py` plus `alembic_version`:
  - Identity & Org: `user` (`role` enum incl. `faculty`, `hod_admin`, `super_admin`), `department`, `designation`.
  - Records & Files: `ip_record`, `ip_file`, `ip_contributor`, `external_contributor`, `master_ip_record`, `master_ip_contributor`, `faculty_ip_association`, `field_provenance`, `faculty_profile_snapshot`.
  - Pipeline & Verification: `processing_job`, `verification_attempt`, `master_verification_attempt`.
  - Governance & Audit: `association_request`, `duplicate_case`, `conflict_case`, `identity_conflict`, `notification`, `audit_log`, `security_event`, `rate_limit_state`, `password_reset_otp`.
- **Snapshot & Attribution Guarantees:** `ip_record` stores `historical_department_id` / `historical_department_name` at upload/import time alongside `faculty_profile_snapshot` so later transfers preserve historical department attribution. Internal `IpContributor` departments resolve strictly via `User.department_id -> Department.name`; externals and unresolved contributors store `department = None`.
- **Alembic Chain (`001` -> `013`):**
  `001_initial_schema` -> `002_remove_ip_identifier_uniqueness` -> `003_remove_serial_number_uniqueness` -> `52ce3b033131` (master records) -> `005_association_notification_enhancements` -> `006_canonical_data_verification_decision` -> `f5cfdeecb51b` -> `007_processing_status_completed_with_errors` -> `007a_add_hod_admin_to_user_role` -> `008_single_active_hod_per_department` (`uq_active_hod_per_department`) -> `009_grant_date_as_date` -> `010_add_ip_record_is_archived` -> `011_assoc_live_pair_unique` (`uq_assoc_live_pair_per_record`) -> `012_add_certificate_date` -> `013_password_reset_otp`.
  - *Note:* Revisions below `006` are forward-only in practice because `005` uses an unnamed FK drop on downgrade (`007a` downgrade is a no-op). `009` and `012` store `grant_date` / `certificate_date` as SQL `DATE` (`YYYY-MM-DD`).

---

## 3. Authentication, CSRF & Rate Limiting

- **Password & OTP Hashing:** Argon2id (`time_cost=2`, `memory_cost=65536`, `parallelism=2`). `_SENSITIVE_COLUMNS` strips `password_hash` from all generic model serializers.
- **JWT & Cookies (`app/core/security.py`, `app/api/auth.py`):** HS256 JWTs signed by `SECRET_KEY` carry explicit `token_type` (`"access"` default 30 min, `"refresh"` default 7 days). Protected endpoints reject `"refresh"` tokens; `POST /api/v1/auth/refresh` rejects `"access"` tokens and requires valid refresh credentials. Dual cookie (`access_token`, `refresh_token`, `HttpOnly`, `SameSite=none` + `Secure` in prod) + `Authorization: Bearer` header supported for cross-origin SPAs.
- **Double-Submit CSRF (`app/main.py`):** State-changing requests (`POST/PUT/PATCH/DELETE`) require matching `csrf_token` cookie and `X-CSRF-Token` header unless using `Authorization: Bearer <access_token>`. CSRF runs before CORS; `OPTIONS` preflights bypass rate limiting.
- **Rate Limiting (`app/core/security_middleware.py`, `app/api/deps.py`):** Two-layer sliding/fixed window throttles (`InMemoryRateLimiter` + DB `rate_limit_state`) for login IP/account, forgot-password/OTP IP & email cooldown, uploads, searches, and global API/min (`100` default). Multi-worker scaling shares limits per-process until backed by Redis.
- **Resend Password-Reset OTP (`app/api/auth.py`, `app/services/transactional_email.py`):** Exclusive to Resend HTTP API (`https://api.resend.com/emails`) via async `httpx`. Generates CSPRNG 6-digit OTPs stored only as Argon2id hashes in `password_reset_otp`, 5-minute TTL, 5 verification attempts, 60-second resend cooldown, per-email/IP rate limiting, atomic single-use `reset_token`, generic anti-enumeration responses, and honest `503 EMAIL_UNAVAILABLE` when unconfigured.

---

## 4. Document Processing, OCR & Verification Pipeline

1. **In-Process Execution:** `POST /api/v1/uploads/` persists `IpRecord` + `IpFile` + `ProcessingJob` (`QUEUED`) and enqueues `run_document_pipeline` in FastAPI `BackgroundTasks` (diagram preserved at [workflow-diagram.svg](workflow-diagram.svg)). On server spin-up/recycle, `APScheduler` (`requeue_stuck_pipelines`) recovers missing local cache files from Google Drive and re-drives non-terminal stuck jobs (strictly skipping `GRANTED` records).
2. **OCR Sequence (`app/services/ocr_pipeline.py`):**
   - Magic-byte, MIME, size (`MAX_UPLOAD_BYTES`), and encryption (`doc.needs_pass`) / corrupt-PDF safety gates (`_load_pdf_text_with_error`).
   - PyMuPDF native embedded text extraction; if an image-wrapped cover page (`<= 2` fonts, `>= 85%` cover image) exhibits corrupted digit-letter glyphs (`26t02t2024`, `5'15033`), overrides page 1 only at `250 DPI` via local Tesseract.
   - Scanned PDFs render cover page 1 at `250 DPI` and pages `2..8` at `144 DPI`, trying raw Tesseract first before lazy contrast/Otsu preprocessing; external OCR.Space runs only if local engines produce zero text and `OCRSPACE_API_KEY` + `OCRSPACE_FALLBACK_ENABLED=true` are set.
   - `pyzbar` / OpenCV decodes barcodes/QRs across the first `3` certificate/cover pages.
3. **Structured Extraction & Canonical Normalization (`app/services/extraction.py`, `app/services/canonical.py`):**
   - Rejects QR verification URLs (`http...`, `://`, `.aspx`, `len > 24`) from overriding `patent_number`.
   - Keeps `(22)` filing date, `(43)` publication date, register recordal dates, duplicate print dates, and `(45)` / `Granted On Dated` grant dates strictly separated; rejects `01/01/1900` sentinel and never fabricates full dates from bare years.
   - Prevents WO A1, US A1, EP A1, and IN A publications from promoting into `patent_number`, and suppresses Section 43(2) multi-record tabular grant registers (`is_multi_record_table`).
   - Generalized `_extract_st9_inventors` removes multi-column title heading bleed dynamically using extracted title words without excluding comma/country-tagged inventor names.
4. **12-Agent Orchestration (`app/workers/orchestrator_task.py`):**
   `DocumentClassificationAgent` -> `QRAnalysisAgent` -> `OCRExtractionAgent` -> `DocumentUnderstandingAgent` -> `VerificationAgent` -> `FacultyIdentityResolutionAgent` -> `DuplicateDetectionAgent` -> `ConflictResolutionAgent` -> `AssociationRecommendationAgent` -> `DataQualityAgent` -> `FinalVerificationAgent` -> `ReportAnalyticsAgent`. Agents recommend only; `orchestrator_task.py` owns DB writes and enforces top-level `GRANTED` immutability across direct calls, persistence, and stuck-pipeline requeues.

---

## 5. Business Rules & Governance (Rules A–F)

- **Rule A (Uploader Auto-Association):** Uploader is automatically associated server-side; self-association requests are rejected (`400`/`422`).
- **Rule B (Explicit Co-Author Association):** Only the uploader (or Super Admin) may initiate faculty association requests (`POST /api/v1/associations/`, `send-all`, `POST /api/v1/faculty/{id}/associate/{fid}`). Duplicate, cross-master, and reverse-direction live requests are blocked by `_lock_association_scope`, `_has_live_pair_request`, `_live_reviewer_request`, and `uq_assoc_live_pair_per_record` (`409`). Only the target faculty recipient may respond (`403` otherwise).
- **Rule C (External Contributor Exclusion):** Contributors marked `is_external=True` (or unresolved `PROBABLE_INTERNAL`/`AMBIGUOUS_INTERNAL`) never get internal accounts, notifications, or association requests. Both automated dispatch and manual association creation reject `is_external=True` targets (`422 EXTERNAL_CONTRIBUTOR_FORBIDDEN`).
- **Rule D (HOD Strictly Read-Only):** HOD accounts require `Designation.title.upper() == "HOD"` (1 active HOD per department enforced by migration `008`). Every mutation route (`verification`, `associations`, `faculty`, `duplicates`, `conflicts`, `/hod/reminders`) rejects `hod_admin` with `403`. HOD reads (`/hod/*`, file downloads, institutional history) are scoped by `_hod_visible_record_ids` to represented departments after faculty associations complete.
- **Rule E (Super Admin Transactional Grant):** Only `super_admin` can perform manual institutional verification (`POST /api/v1/verification/institutional/{id}`) and final patent grant (`POST /api/v1/admin/ip-records/{id}/grant`). Grant locks the record (`SELECT ... FOR UPDATE`), validates `confirm: true`, `VERIFIED` state, zero pending internal approvals, active uploader, zero open duplicates/conflicts, completed processing, and official identifier presence, then persists `workflow_state = "GRANTED"` and `AuditLog(action="PATENT_GRANTED")` in one atomic transaction.
- **Rule F (Immutability & Security):** `GRANTED` records return `409 RECORD_TERMINAL` (`422 GRANT_ALREADY_GRANTED` on double-grant) on all edit/association/verification/worker mutation paths.

---

## 6. Persistent Storage & Standardized Exports

- **Google Drive Storage (`app/services/storage.py`):** Designed for ₹0.00 hosting on personal Google accounts (15 GB quota via OAuth 2.0 User Credentials rather than Workspace Service Accounts, which have 0-byte personal quota). Path traversal is blocked, temp files are cleaned on error, and `StorageAuthenticationError` (`503 STORAGE_AUTH_ERROR`) / circuit-breaker triggers cleanly if a refresh token expires or revokes. In production (`APP_ENV=production|staging|prod`), `STORAGE_BACKEND=gdrive` fails fast on startup if credentials or `GOOGLE_DRIVE_FOLDER_ID` are missing.
- **Standardized Exports (`app/services/export_renderers.py`, `app/api/search_analytics_exports.py`, `app/api/exports.py`):**
  - Strictly supports `pdf` and `excel` (legacy CSV/JSON/DOCX/TXT return `422`), scoped server-side by user role/department (`COALESCE(master_ip_id, id)` analytics parity).
  - Exact columns: `S.No`, `Patent Title`, `Patent Number`, `Grant Date`, `Authors Name & Department`.
  - Calendar dates use `Asia/Kolkata` (`_local_calendar_date`) to prevent midnight UTC-to-IST off-by-one shifts. PDFs use A4 landscape (`842x595 pt`) with repeating navy headers and `Page X of Y`; `.xlsx` files use valid OOXML `inlineStr` cells (preventing Excel formula injection), frozen header pane, `autoFilter`, and numeric Excel serial dates (`dd-mm-yyyy`).
