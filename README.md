# Faculty Patent Collection & Verification Portal (FPP)

Institutional web portal for collecting, extracting, verifying, associating, governing, and exporting **faculty patents and design registrations** on a ₹0.00 / free-first infrastructure stack.

> **Core Principle:** AI and OCR assist extraction; deterministic rules validate; evidence supports; humans resolve uncertainty; PostgreSQL stores controlled results.

---

## Key Capabilities

- **Zero-Cost, In-Process Document Pipeline:** FastAPI `BackgroundTasks` executes the 12-agent extraction and validation pipeline without Celery or Redis.
- **Local-First Multi-Jurisdiction OCR:** PyMuPDF embedded text extraction -> optional PaddleOCR -> local Tesseract (`250 DPI` cover / `144 DPI` inner pages + targeted corrupt-wrapper override) -> optional OCR.Space emergency fallback -> `pyzbar`/OpenCV QR decoding. Covers Indian patent certificates (Rule 74), Indian journal publications (u/s 11A), EP B1, WIPO/PCT, and US patents.
- **Strict Role-Separated Governance Workflow:**
  - **Faculty (`faculty`):** Upload patent/design documents, auto-associated as uploader, confirm metadata reviews, send association requests to other internal co-authors, and accept/reject incoming requests.
  - **HOD (`hod_admin`):** Strictly **read-only** department-scoped oversight (`1` active HOD per department enforced at DB level). Sees records only after faculty associations complete.
  - **Super Admin (`super_admin`):** Institution-wide analytics, faculty/department/designation CRUD, duplicate/conflict resolution, manual institutional verification fallback, and transactional row-locked **Patent Grant** (`GRANTED` terminal state).
- **Controlled Department Attribution:** Internal faculty departments resolve exclusively from `User.department_id -> Department.name` (never guessed from OCR). External contributors (`is_external=True`) store `department=None`, render as `(External)`, and are blocked from receiving internal association requests.
- **Standardized Official Exports:** Role-scoped, pixel-clean **PDF** (A4 Landscape, repeating headers, `Page X of Y`) and OOXML **Excel (`.xlsx`)** (`Patents Report`, frozen header, `autoFilter`, serial `dd-mm-yyyy` grant dates) using `Asia/Kolkata` calendar parity.
- **Resend Password-Reset OTP Flow:** 6-digit CSPRNG OTP with 5-minute expiry, 5-attempt lockout, 60-second cooldown, hashed DB storage (`password_reset_otp`), and single-use reset token.
- **Persistent Free Storage (`STORAGE_BACKEND=gdrive`):** Google Drive OAuth 2.0 user credentials (15 GB free quota) with automatic on-demand recovery after container restarts on Render free tier.

---

## Technology Stack

| Layer | Technology |
|---|---|
| **Backend API** | Python 3.12, FastAPI, Pydantic v2 (`pydantic-settings`), Uvicorn, Structlog |
| **Database & Migrations** | PostgreSQL 16 (Neon managed in prod), SQLAlchemy 2.0 (`asyncpg` + `psycopg2`), Alembic (`001` -> `013`) |
| **OCR, PDF & Exports** | PyMuPDF (`fitz`), Tesseract OCR, `pyzbar`, OpenCV (`headless`), stdlib OOXML ZIP builder |
| **Frontend** | React 19, TypeScript, Vite 8, React Router DOM, TanStack React Query, React Hook Form + Zod |
| **Auth & Security** | Argon2id password/OTP hashing, HS256 JWT (`access` + `refresh`), HttpOnly `SameSite` cookies + double-submit CSRF |
| **Email & Storage** | Resend HTTP API (`httpx`, password-reset OTP), Google Drive API v3 (OAuth 2.0), optional S3/R2 & local storage |

---

## Core Patent Lifecycle Workflow

```
Upload (PDF/Image)
  └─▶ In-Process 12-Agent Orchestrator (BackgroundTasks)
        ├─▶ Metadata, Patent/App Numbers, Dates, Title & Contributors Extracted
        ├─▶ Faculty Identity Match (CONFIRMED_INTERNAL / PROBABLE / AMBIGUOUS / EXTERNAL)
        └─▶ Uploader Auto-Associated ─▶ Explicit Requests to Other Internal Co-Authors
              └─▶ All Internal Accept ─▶ FACULTY_ASSOCIATION_COMPLETE
                    └─▶ Super Admin Manual/Official Check ─▶ VERIFIED
                          └─▶ Super Admin Row-Locked Grant (confirm=true) ─▶ GRANTED (Immutable)
```

---

## Local Development Quick Start

1. **Prerequisites:** Python 3.12, Node.js 20+, PostgreSQL 16, Tesseract OCR, and `libzbar` (see [Development & Setup Guide](docs/DEVELOPMENT_AND_SETUP.md)).
2. **Configure environment:** Copy `.env.example` to `.env` (and `backend/.env` if needed) with local PostgreSQL credentials. Never commit `.env` files.
3. **Install & migrate backend (from repository root):**
   ```powershell
   cd backend
   python -m venv .venv
   .\.venv\Scripts\activate
   pip install -r requirements.txt
   cd ..
   .\backend\.venv\Scripts\python.exe -m alembic -c alembic.ini upgrade head
   ```
4. **Verify OCR dependencies & start services:**
   ```powershell
   .\backend\.venv\Scripts\python.exe scripts/check_ocr_deps.py
   .\backend\.venv\Scripts\python.exe -m uvicorn app.main:app --app-dir backend --reload --port 8000
   ```
   ```powershell
   cd frontend
   npm install
   npm run dev
   ```
5. Open `http://localhost:5173`. Demo credentials are never committed; create local accounts via `backend/create_test_users.py` or `scripts/staging/provision_staging.py` against a disposable database only.

---

## Documentation Index

| Document | Contents |
|---|---|
| [Architecture](docs/ARCHITECTURE.md) | System topology, database schema & Alembic history (`001`->`013`), auth/CSRF, workflow rules A–F, OCR pipeline, exports |
| [Development & Setup](docs/DEVELOPMENT_AND_SETUP.md) | Prerequisites, cleaned environment variable reference, local & demo startup, Tesseract/OCR, Google Drive & Resend OTP setup |
| [Testing & Quality](docs/TESTING_AND_QUALITY.md) | DB safety guards, backend/frontend/Playwright test results, 40-doc multi-jurisdiction OCR benchmark & known limits |
| [Deployment & Operations](docs/DEPLOYMENT_AND_OPERATIONS.md) | Cloudflare Pages, Render Docker, Neon PostgreSQL, production guards, backups, rollback & release checklist |
