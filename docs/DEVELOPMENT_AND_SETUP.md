# Development & Setup Guide

Complete local environment setup, dependency installation, database migration, OCR verification, Google Drive configuration, and Resend OTP setup ([README](../README.md) | [Testing](TESTING_AND_QUALITY.md)).

---

## 1. Prerequisites

| Component | Requirement | Notes |
|---|---|---|
| **Python** | `3.12+` (`3.11+` supported) | Virtual env at `backend/.venv` |
| **Node.js** | `20+` (`npm`) | Powers React 19 + Vite frontend |
| **PostgreSQL** | `16+` (18 supported locally) | Single source of truth |
| **Tesseract OCR** | Latest binary on `PATH` or `TESSERACT_CMD` | Required for scanned PDFs (`eng` lang pack) |
| **ZBar (`libzbar`)** | OS package | Required by `pyzbar` for certificate QR decode |

*(No Redis, no Celery, and no Docker required for native local development.)*

Install OS OCR/QR packages:
- **Windows:** `winget install UB-Mannheim.TesseractOCR` (default `C:\Program Files\Tesseract-OCR\tesseract.exe`; set `TESSERACT_CMD` if not on `PATH`)
- **Debian/Ubuntu:** `sudo apt-get update && sudo apt-get install -y tesseract-ocr tesseract-ocr-eng libzbar0`
- **macOS:** `brew install tesseract zbar`

Verify OCR availability anytime:
```powershell
.\backend\.venv\Scripts\python.exe scripts/check_ocr_deps.py
```

---

## 2. Environment Configuration & Variable Audit

Copy [`.env.example`](../.env.example) to `.env` (and/or `backend/.env` — process env overrides `backend/.env` which overrides root `.env`). Never commit `.env`, `backend/.env`, `*.bak`, or JSON credential files (all are ignored by [`.gitignore`](../.gitignore)). Frontend production builds use [`frontend/.env.production.example`](../frontend/.env.production.example) -> `frontend/.env.production`.

### Variable Classification Matrix (Names Only)

| Category | Status | Variables |
|---|---|---|
| **Core App & Auth** | **ACTIVE** | `APP_NAME`, `APP_ENV`, `SECRET_KEY`, `DEBUG`, `API_PREFIX`, `CORS_ORIGINS`, `DATABASE_URL`, `JWT_ALGORITHM`, `JWT_ACCESS_TOKEN_MINUTES`, `JWT_REFRESH_TOKEN_DAYS`, `COOKIE_SECURE`, `COOKIE_SAMESITE` |
| **Uploads & Local Storage** | **ACTIVE** | `STORAGE_BACKEND`, `LOCAL_STORAGE_ROOT`, `MAX_UPLOAD_BYTES`, `MAX_PDF_PAGES`, `MAX_IMAGE_DIMENSION`, `ALLOWED_EXTENSIONS` |
| **Local & Fallback OCR** | **ACTIVE / CONDITIONAL** | `TESSERACT_CMD`, `TESSERACT_LANGS`, `OCRSPACE_FALLBACK_ENABLED`, `OCRSPACE_API_KEY`, `OCRSPACE_API_URL`, `OCRSPACE_LANGUAGE`, `OCRSPACE_OCR_ENGINE`, `OCRSPACE_TIMEOUT_SECONDS`, `OCRSPACE_MAX_RETRIES`, `OCRSPACE_BACKOFF_SECONDS` *(leave `OCRSPACE_API_KEY` empty for offline OCR)* |
| **Official Verification** | **ACTIVE / CONDITIONAL** | `VERIFICATION_TIMEOUT_SECONDS`, `VERIFICATION_RETRIES`, `VERIFICATION_CACHE_TTL_SECONDS`, `VERIFICATION_DEFAULT_COUNTRY`, `IPINDIA_ENABLED`, `IPINDIA_SEARCH_URL`, `IPINDIA_TIMEOUT_SECONDS` |
| **Rate Limiting & Lockout** | **ACTIVE** | `RATE_LIMIT_LOGIN_PER_IP`, `RATE_LIMIT_LOGIN_PER_ACCOUNT`, `RATE_LIMIT_UPLOAD_PER_HOUR`, `RATE_LIMIT_SEARCH_PER_MINUTE`, `RATE_LIMIT_API_PER_MINUTE`, `ACCOUNT_LOCKOUT_ATTEMPTS`, `ACCOUNT_LOCKOUT_SECONDS` |
| **Password-Reset OTP (Resend)** | **ACTIVE / REQUIRED IN PROD** | `RESEND_API_KEY`, `RESEND_SENDER_EMAIL` (`onboarding@resend.dev` for verified-account testing), `RESEND_SENDER_NAME`, `RESEND_TIMEOUT_SECONDS`, `RESEND_MAX_RETRIES`, `PASSWORD_RESET_OTP_EXPIRY_MINUTES` (`5`), `PASSWORD_RESET_OTP_MAX_ATTEMPTS` (`5`), `PASSWORD_RESET_OTP_COOLDOWN_SECONDS` (`60`) |
| **Google Drive Storage (`STORAGE_BACKEND=gdrive`)** | **CONDITIONAL / REQUIRED IN PROD** | `GOOGLE_DRIVE_FOLDER_ID`, `GOOGLE_DRIVE_CLIENT_ID`, `GOOGLE_DRIVE_CLIENT_SECRET`, `GOOGLE_DRIVE_REFRESH_TOKEN`, `GOOGLE_DRIVE_SERVICE_ACCOUNT_JSON` (Workspace only) |
| **S3 / Cloudflare R2 Alternative** | **CONDITIONAL** | `S3_ENDPOINT_URL`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, `S3_BUCKET_NAME`, `S3_REGION_NAME` |
| **Background Scheduler** | **CONDITIONAL** | `SCHEDULER_ENABLED`, `SCHEDULER_REMINDER_INTERVAL_HOURS`, `SCHEDULER_EXPIRY_CHECK_INTERVAL_HOURS`, `SCHEDULER_REMINDER_BEFORE_EXPIRY_DAYS`, `SCHEDULER_DEFAULT_EXPIRY_DAYS`, `SCHEDULER_PIPELINE_RECOVERY_INTERVAL_MINUTES`, `SCHEDULER_PIPELINE_STUCK_AFTER_SECONDS` |
| **Frontend Static Build** | **ACTIVE / REQUIRED IN PROD** | `VITE_API_BASE_URL` (e.g. `https://api.example/api/v1`) |
| **Unrelated / Legacy Email** | **DEPRECATED FOR PASSWORD RESET** | `SMTP_ENABLED`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM_NAME`, `SMTP_FROM_EMAIL`, `SMTP_USE_TLS`, `SMTP_TIMEOUT_SECONDS`, `BREVO_API_KEY`, `BREVO_SENDER_EMAIL`, `BREVO_SENDER_NAME`, `BREVO_TIMEOUT_SECONDS`, `RESET_TOKEN_EXPIRY_HOURS`, `FRONTEND_RESET_URL` |
| **Removed Unused Variables** | **REMOVED IN CLEANUP** | `JWT_SECRET`, `OLLAMA_BASE_URL`, `OLLAMA_MODEL`, `CLAMAV_HOST`, duplicate `BREVO_API`, unused `RESEND_FROM_EMAIL` |

---

## 3. Backend, Frontend & Database Setup

### Backend Installation (`backend/requirements.txt`)
*(Note: `backend/pyproject.toml` has no `[build-system]` table; install runtime packages from `backend/requirements.txt`.)*
```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
pip install pytest pytest-asyncio httpx
```

### Alembic Database Migrations
Always run Alembic from the **repository root** with `-c alembic.ini` (running inside `backend/` fails with `No 'script_location' key`). Point `DATABASE_URL` explicitly at your disposable local database (`test_fpp`), never production Neon unless approved:
```powershell
$env:DATABASE_URL='postgresql+asyncpg://postgres@localhost:5432/test_fpp'
.\backend\.venv\Scripts\python.exe -m alembic -c alembic.ini upgrade head
.\backend\.venv\Scripts\python.exe -m alembic -c alembic.ini current
.\backend\.venv\Scripts\python.exe scripts/check_migration_parity.py
```

### Disposable Staging / Demo Data Seeding
- **Isolated Staging Fixtures (`stg-*` prefix):**
  ```powershell
  $env:STAGING_DATABASE_URL='postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/faculty_portal_staging'
  python scripts/staging/provision_staging.py --create-database --migrate
  python scripts/staging/teardown_staging.py --yes
  ```
- **Caution:** `backend/create_test_users.py` reads the active `DATABASE_URL` directly (do NOT run when `.env` points to production). An `"HOD"` `Designation` (`title = "HOD"`) must exist for HOD role assignment.

### Running Locally
```powershell
# Terminal 1 — Backend (from repo root)
$env:DATABASE_URL='postgresql+asyncpg://postgres@localhost:5432/test_fpp'
$env:APP_ENV='development'
$env:COOKIE_SECURE='false'
.\backend\.venv\Scripts\python.exe -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8000 --reload

# Terminal 2 — Frontend
cd frontend
npm install
npm run dev
```

---

## 4. Google Drive Persistent Storage Setup (₹0.00 OAuth Setup)

Standard personal Google accounts provide **15 GB free** storage, whereas Google Service Accounts have **0 byte** personal Drive quota (`403 Storage quota exceeded`). Therefore, FPP uses **OAuth 2.0 User Credentials (Desktop App)** with `https://www.googleapis.com/auth/drive.file`.

1. **Google Cloud Console (One-Time):**
   - Create a project (no billing required) and enable **Google Drive API**.
   - Configure **OAuth consent screen** (`External`), add scope `https://www.googleapis.com/auth/drive.file`, and add your `@gmail.com` under **Test users**.
   - **CRITICAL — Publish App (`In production`):** Leaving the consent screen in *"Testing"* causes Google to revoke OAuth refresh tokens after **7 days** (`invalid_grant: Token has been expired or revoked`). Click **PUBLISH APP** on the OAuth Consent Screen overview.
   - Create **Credentials -> OAuth client ID -> Desktop app**.
2. **Generate & Save Refresh Token:**
   ```powershell
   .\backend\.venv\Scripts\python.exe scripts/setup_google_drive.py
   # Or non-interactive auto-save to .env and backend/.env (creates .env.bak):
   .\backend\.venv\Scripts\python.exe scripts/setup_google_drive.py --save-env
   # Verify existing token and Drive folder health:
   .\backend\.venv\Scripts\python.exe scripts/setup_google_drive.py --check-status
   ```
3. **Migrate Existing Local Files to Google Drive:**
   ```powershell
   python scripts/migrate_storage_to_gdrive.py --dry-run
   python scripts/migrate_storage_to_gdrive.py          # uploads & verifies SHA-256 bit-for-bit
   python scripts/migrate_storage_to_gdrive.py --cleanup  # optional removal of local copies after verification
   ```

---

## 5. Resend Password-Reset OTP Setup

- Set `RESEND_API_KEY` (Sending-access key) and `RESEND_SENDER_EMAIL` in `backend/.env` (or Render dashboard env vars).
- Until a custom sending domain is verified in Resend (`https://resend.com/domains`), leave `RESEND_SENDER_EMAIL=onboarding@resend.dev` (`RESEND_SENDER_NAME=Faculty Patent Portal`) and test delivery only to your Resend account's verified email address.
- When `RESEND_API_KEY` is empty, `POST /api/v1/auth/forgot-password` returns `503 EMAIL_UNAVAILABLE` honestly rather than faking success.

---

## 6. Verification Commands & Common Troubleshooting

- **Backend & Frontend Suites:** See [Testing & Quality](TESTING_AND_QUALITY.md) for full `pytest`, `tsc`, Vitest, Vite build, and Playwright commands.
- **`EPERM` / Localhost Binding in Sandboxes:** Local PostgreSQL `5432` and browser/uvicorn ports require running outside restrictive network sandboxes.
- **Playwright Multi-Worker `429` Errors:** Local middleware enforces `RATE_LIMIT_API_PER_MINUTE=100` on `127.0.0.1`; pass `--workers=1` or set `$env:E2E_TEST='1'` on the uvicorn process (never set `E2E_TEST=1` in production!).
- **Windows `vitest` Thread Hangs:** `frontend/vite.config.ts` / `vitest.config.ts` uses fork/isolated config with 15s test timeout to avoid React 19 JSDOM worker hangs.
