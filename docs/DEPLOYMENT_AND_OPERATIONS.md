# Deployment & Operations Guide

Production topology, zero-cost platform settings, security startup guards, backups, rollback procedures, and operational release checklist ([README](../README.md) | [Architecture](ARCHITECTURE.md) | [Development & Setup](DEVELOPMENT_AND_SETUP.md)).

> Contains **zero** secret values. Supply all credentials through platform secret managers (Render Dashboard, Cloudflare Pages build env).

---

## 1. Production Architecture (₹0.00 Stack)

| Tier | Platform | Live / Planned Endpoint & Spec |
|---|---|---|
| **Frontend Static SPA** | Cloudflare Pages | `https://faculty-patent-collection-and-verification-portal.pages.dev` — `npm run build` in `frontend/`, output `frontend/dist`, SPA fallback automatic |
| **Backend API + Worker** | Render Web Service (`render.yaml`, `Dockerfile`) | `https://faculty-patent-portal-api.onrender.com` — Docker (`python:3.12-slim` + `tesseract-ocr`, `tesseract-ocr-eng`, `libzbar0`, `libgl1`, `libglib2.0-0`), non-root `appuser`, `WEB_CONCURRENCY=2`, `512 MB RAM`, sleeps after `15m` idle (`autoDeploy: false` in `render.yaml`) |
| **Database** | Neon Serverless PostgreSQL 16 | Managed `neondb` (`sslmode=require`), `preDeployCommand: alembic -c /app/alembic.ini upgrade head` |
| **Document Storage** | Google Drive API v3 (`STORAGE_BACKEND=gdrive`) | Personal `@gmail.com` 15 GB quota via OAuth 2.0 User Credentials; backend-proxied streaming only (`GET /api/v1/ip-records/{id}/file`) |
| **OTP Transactional Email** | Resend HTTP API (`https://api.resend.com/emails`) | Exclusive provider for password-reset 6-digit OTPs |

*(Bare VM alternative: `uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 2 --proxy-headers --forwarded-allow-ips="*"` behind nginx/Caddy TLS with persistent disk and `tesseract-ocr` + `libzbar0` installed.)*

---

## 2. Production Environment Variables & Startup Fail-Fast Guards

### Cloudflare Pages (Build-Time)
- `VITE_API_BASE_URL=https://faculty-patent-portal-api.onrender.com/api/v1` *(baked into static bundle at build time; verify CDN propagation of updated JS chunks after deploy).*

### Render Backend Service (Runtime Secrets & Config)
- **Required Security & DB:**
  - `APP_ENV=production`, `DEBUG=false`
  - `SECRET_KEY` (48+ random chars; rotating invalidates all JWT/CSRF sessions)
  - `DATABASE_URL` (`postgresql+asyncpg://USER:PASSWORD@HOST/neondb?sslmode=require`)
  - `CORS_ORIGINS=https://faculty-patent-collection-and-verification-portal.pages.dev` (never `*`)
  - `COOKIE_SECURE=true`, `COOKIE_SAMESITE=none` (required for cross-domain SPA cookie refresh)
- **Required Storage (`STORAGE_BACKEND=gdrive`):**
  - `STORAGE_BACKEND=gdrive`, `LOCAL_STORAGE_ROOT=/data/storage`
  - `GOOGLE_DRIVE_FOLDER_ID`, `GOOGLE_DRIVE_CLIENT_ID`, `GOOGLE_DRIVE_CLIENT_SECRET`, `GOOGLE_DRIVE_REFRESH_TOKEN` *(OAuth consent screen MUST be **In production** or tokens expire after 7 days!)*
- **Required Email OTP (`Resend`):**
  - `RESEND_API_KEY`, `RESEND_SENDER_EMAIL` *(verified custom institutional domain for external recipients)*, `RESEND_SENDER_NAME=Faculty Patent Portal`
- **Optional:** `OCRSPACE_API_KEY`, `IPINDIA_ENABLED=false` (remains manual while no free InPASS REST API exists), `WEB_CONCURRENCY=2` *(do NOT set `PORT`; Render injects it)*.

### Startup Fail-Fast Guards (`app/core/config.py`)
When `APP_ENV` is `production`, `staging`, `prod`, or `release`, startup aborts if:
- `SECRET_KEY` is `< 32` chars or contains `change-me`, `dev-secret`, `dev-jwt`, `insecure`, `please-change`, or `example`.
- `COOKIE_SECURE` is `false` or `CORS_ORIGINS` contains `*` / lacks a non-localhost origin.
- `DATABASE_URL` points to `@localhost` / `@127.0.0.1` or contains `change-me`.
- `STORAGE_BACKEND=gdrive` lacks required OAuth/Service Account credentials + folder ID (never silently falls back to ephemeral container disk).

---

## 3. Migrations, Seeding & Health Monitoring

1. **Alembic Pre-Deploy:** `alembic -c /app/alembic.ini upgrade head` runs automatically per Render deploy (`render.yaml`). Verify `012` and `013_password_reset_otp` are applied cleanly on staging/Neon when authorized.
2. **First-Time Seed (Blank DB Only):** Run `python create_test_users.py` inside Render Shell only once on an empty DB, immediately change `admin@faculty.edu` credentials, create `"HOD"` designation (`title="HOD"`), seed institutional departments, and remove test accounts. Never run `create_test_users.py` against populated production data.
3. **Health Probes:**
   - `GET /healthz` -> `200 {"status": "ok"}` (Render health check)
   - `GET /readyz` -> `200 {"status": "ready"}` *(Note: `/healthz` and `/readyz` currently report app readiness statically without running a DB `SELECT 1` probe.)*
   - `GET /metrics` -> JSON runtime metrics.
   - Smoke verify: `GET /api/v1/auth/me` unauthenticated (`401`), `POST /api/v1/auth/login` (`Set-Cookie: Secure` + `csrf_token`), and authenticated `GET /api/v1/auth/me`.

---

## 4. Backup, Recovery & Rollback Procedures

- **Neon PITR & Manual Backups:** Neon free tier retains 24-hour PITR (paid up to 30 days). Before schema migrations or bulk changes, take a `pg_dump` snapshot (strip `+asyncpg` from DSN):
  ```bash
  pg_dump "$DATABASE_URL_PSQL" --format=custom --file "portal-$(date +%F).dump"
  ```
  *(Helper scripts `scripts/create_db_backup.py`, `scripts/restore_db_from_backup.py`, `scripts/validate_backup.py` also exist in repo.)*
- **Application Rollback:** Render Dashboard -> **Deploys -> Rollback to this deploy**; Cloudflare Pages -> **Deployments -> Rollback**.
- **Database Rollback:** Restore from Neon PITR/snapshot/branch (**do NOT run `alembic downgrade`**, as `005` downgrade fails on unnamed FK drops and `009`/`012` alter date types). Requires dual operator authorization.
- **Container Wipe Recovery:** If Render recycles `/data/storage`, `StorageService.get_file_path()` restores files on demand from Google Drive and `APScheduler` (`requeue_stuck_pipelines`) automatically resumes stranded non-terminal jobs while skipping `GRANTED` records.

---

## 5. Hosted Staging Architecture Constraints

When provisioning a hosted staging environment (`APP_ENV=staging`), avoid pointing `STAGING_DATABASE_URL` at any `neon.tech` / `onrender.com` / `supabase` production marker host (blocked by `scripts/staging/guard.py`). Also never set `E2E_TEST=1` on a public/production instance (applies ×10,000 rate-limit relaxation).

---

## 6. Operational Limitations & Production Readiness Checklist

### Known Operational Caveats (Honest Disclosure)
- **Single-Node State (`WEB_CONCURRENCY=2`):** `InMemoryRateLimiter` (`security_middleware.py`), export job cache (`export_job`), and `storage/runtime_settings.json` are per-process/local-file. Under multiple workers, rate limits apply per worker and export creation/download can hit different workers unless consolidated to Redis/DB or `WEB_CONCURRENCY=1`.
- **Audit IP & Refresh Rotation:** `audit_log.ip_address` is not currently populated (`"—"`); refresh tokens lack per-token `jti` revocation tracking.
- **OpenAPI Endpoints Exposed:** `/docs`, `/redoc`, `/openapi.json` remain accessible unless disabled for `APP_ENV=production`.
- **Staging & Prod DB State:** As of latest pre-commit verification, local `test_fpp` sits at Alembic `013`, frozen `faculty_portal_staging` sits untouched at `011`, and production Neon has **not** yet received migrations `012`/`013`.

### Pre-Go-Live Operator Checklist
- [ ] Apply Alembic migrations `012` and `013` cleanly on Neon production (after Neon backup snapshot).
- [ ] Verify Google Cloud OAuth Consent Screen is set to **"In production"** and refresh token passes `python scripts/setup_google_drive.py --check-status` (`STORAGE_BACKEND=gdrive` configured on Render).
- [ ] Configure Resend custom sending domain, set `RESEND_API_KEY` + verified `RESEND_SENDER_EMAIL` on Render, and run live OTP test.
- [ ] Confirm `VITE_API_BASE_URL` matches Render API URL on Cloudflare Pages and verify propagated JS bundle chunks.
- [ ] Decide on `WEB_CONCURRENCY` (`1` vs Redis-backed shared rate limits/export store) and optional `/docs` gating.
- [ ] Change default seeded admin password and perform quarterly `pg_dump` restore drill.
