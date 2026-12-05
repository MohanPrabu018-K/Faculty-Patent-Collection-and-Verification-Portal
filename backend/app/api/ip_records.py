from __future__ import annotations

from pathlib import Path
from typing import Any

import structlog
from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import FileResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.config import upload_settings
from app.core.database import get_async_session
from app.core.exceptions import NotFoundError, PortalError
from app.core.logging import log_audit
from app.services.export_renderers import api_date_only
from app.services.storage import get_storage_service
from app.models.base import IpFile, IpRecord

logger = structlog.get_logger()

router = APIRouter(prefix="/api/v1/ip-records", tags=["ip-records"])


def _record_to_dict(record: IpRecord) -> dict[str, Any]:
    return {
        "id": record.id,
        "ip_type": record.ip_type,
        "patent_number": record.patent_number,
        "design_number": record.design_number,
        "application_number": record.application_number,
        "serial_number": record.serial_number,
        "title": record.title,
        "applicant": record.applicant,
        "patentee": record.patentee,
        "verification_status": record.verification_status,
        "processing_status": record.processing_status,
        "workflow_state": record.workflow_state,
        "uploader_id": record.uploader_id,
        "department_id": record.department_id,
        "designation_id": record.designation_id,
        "master_ip_id": record.master_ip_id,
        "filing_date": api_date_only(record.filing_date),
        "registration_date": record.registration_date.isoformat() if getattr(record, "registration_date", None) else None,
        "grant_date": api_date_only(record.grant_date),
        "certificate_date": api_date_only(getattr(record, "certificate_date", None)),
        "published_date": api_date_only(record.published_date or getattr(record, "publication_date", None)),
        "created_at": record.created_at.isoformat() if record.created_at else None,
        "updated_at": record.updated_at.isoformat() if record.updated_at else None,
    }


@router.get("/", status_code=status.HTTP_200_OK)
async def list_ip_records(
    current_user: dict[str, Any] = Depends(get_current_user),
    ip_type: str | None = Query(None),
    verification_status: str | None = Query(None),
    processing_status: str | None = Query(None),
    department_id: str | None = Query(None),
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_async_session),
) -> dict[str, Any]:
    """List IP records with filters.

    Faculty see their own records; super admin sees all with filters.
    """
    user_role = current_user.get("role", "")
    user_id = current_user.get("id")

    query = select(IpRecord)
    count_query = select(func.count()).select_from(IpRecord)
    conditions = []

    if user_role != "super_admin":
        conditions.append(IpRecord.uploader_id == user_id)
    if ip_type:
        conditions.append(IpRecord.ip_type == ip_type)
    if verification_status:
        conditions.append(IpRecord.verification_status == verification_status)
    if processing_status:
        conditions.append(IpRecord.processing_status == processing_status)
    if department_id:
        conditions.append(IpRecord.department_id == department_id)

    if conditions:
        query = query.where(*conditions)
        count_query = count_query.where(*conditions)

    total = (await db.execute(count_query)).scalar_one()
    offset = (page - 1) * per_page
    rows = (await db.execute(query.order_by(IpRecord.created_at.desc()).offset(offset).limit(per_page))).scalars().all()

    return {
        "records": [_record_to_dict(r) for r in rows],
        "total": total,
        "count": len(rows),
        "page": page,
        "per_page": per_page,
        "filters_applied": {
            "ip_type": ip_type,
            "verification_status": verification_status,
            "processing_status": processing_status,
            "department_id": department_id,
        },
    }


@router.get("/{record_id}", status_code=status.HTTP_200_OK)
async def get_ip_record(
    record_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
    db: AsyncSession = Depends(get_async_session),
) -> dict[str, Any]:
    """Get a specific IP record."""
    user_role = current_user.get("role", "")
    user_id = current_user.get("id")

    record = (await db.execute(select(IpRecord).where(IpRecord.id == record_id))).scalar_one_or_none()
    if not record:
        raise NotFoundError("IP record", record_id)
    if user_role != "super_admin" and record.uploader_id != user_id:
        raise PortalError(message="Not authorized", error_code="AUTHORIZATION_ERROR", status_code=403)

    return _record_to_dict(record)


def _resolve_requested_file(files: list[IpFile], file_id: str | None) -> IpFile | None:
    for f in files:
        if not file_id or f.id == file_id:
            return f
    return None


@router.get("/{record_id}/file", status_code=status.HTTP_200_OK)
async def download_ip_record_file(
    record_id: str,
    request: Request,
    current_user: dict[str, Any] = Depends(get_current_user),
    file_id: str | None = Query(None, description="specific stored file; defaults to the first file on the record"),
    db: AsyncSession = Depends(get_async_session),
) -> FileResponse:
    """Download the raw stored file for an IP record (AA1, blueprint §14).

    Authorization (IDOR-safe):
    - super_admin: any record
    - hod_admin: only records from the HOD's own department
    - faculty: only records uploaded by the requesting faculty

    The response filename is the original sanitized name; content is served
    from the private storage root the uploader's key identifies.
    """
    user_role = current_user.get("role", "")
    user_id = current_user.get("id")

    record = (await db.execute(select(IpRecord).where(IpRecord.id == record_id))).scalar_one_or_none()
    if not record:
        raise NotFoundError("IP record", record_id)

    from app.models.base import IpFile

    if user_role == "super_admin":
        pass
    elif user_role == "hod_admin":
        hod_dept = current_user.get("department_id")
        if not hod_dept:
            raise PortalError(message="Not authorized", error_code="AUTHORIZATION_ERROR", status_code=403)
        from app.api.hod import _hod_visible_record_ids

        visible_ids = await _hod_visible_record_ids(db, str(user_id or ""), str(hod_dept))
        if not visible_ids or record.id not in visible_ids:
            raise PortalError(message="Not authorized", error_code="AUTHORIZATION_ERROR", status_code=403)
    elif user_id:
        from app.api.faculty import _faculty_record_scope

        allowed = (
            await db.execute(select(IpRecord.id).where(IpRecord.id == record_id, _faculty_record_scope(str(user_id))))
        ).scalar_one_or_none()
        if not allowed:
            raise PortalError(message="Not authorized", error_code="AUTHORIZATION_ERROR", status_code=403)
    else:
        raise PortalError(message="Not authorized", error_code="AUTHORIZATION_ERROR", status_code=403)

    files_result = await db.execute(
        select(IpFile).where(IpFile.ip_record_id == record_id).order_by(IpFile.created_at)
    )
    files = files_result.scalars().all()
    if not files:
        raise NotFoundError("IP record file", record_id)

    selected = _resolve_requested_file(files, file_id)
    if not selected:
        raise NotFoundError("IP record file", file_id or record_id)

    storage_service = get_storage_service()
    try:
        file_path = storage_service.get_file_path(selected.storage_key)
    except ValueError:
        raise PortalError(message="Invalid storage path", error_code="AUTHORIZATION_ERROR", status_code=403)
    if not file_path or not file_path.is_file():
        raise NotFoundError("Stored file", selected.storage_key)

    log_audit(
        actor=user_id,
        action="IP_RECORD_FILE_DOWNLOADED",
        target_type="ip_record",
        target_id=record_id,
        status="success",
        after={"filename": selected.original_filename, "file_size_bytes": selected.file_size_bytes},
    )
    return FileResponse(
        path=str(file_path),
        media_type=selected.mime_type or "application/octet-stream",
        filename=selected.original_filename,
    )


@router.patch("/{record_id}", status_code=status.HTTP_200_OK)
async def update_ip_record(
    record_id: str,
    request: Request,
    current_user: dict[str, Any] = Depends(get_current_user),
    db: AsyncSession = Depends(get_async_session),
) -> dict[str, Any]:
    """Update an IP record (admin or owner)."""
    user_role = current_user.get("role", "")
    user_id = current_user.get("id")

    record = (await db.execute(select(IpRecord).where(IpRecord.id == record_id))).scalar_one_or_none()
    if not record:
        raise NotFoundError("IP record", record_id)
    if user_role != "super_admin" and record.uploader_id != user_id:
        raise PortalError(message="Not authorized", error_code="AUTHORIZATION_ERROR", status_code=403)

    if (record.workflow_state or "") == "GRANTED":
        raise PortalError(
            message="Granted records are final and cannot be edited",
            error_code="RECORD_TERMINAL",
            status_code=409,
        )

    body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}

    updatable = (
        "title",
        "applicant",
        "patentee",
        "patent_number",
        "design_number",
        "application_number",
        "serial_number",
        "filing_date",
        "grant_date",
        "published_date",
        "contributor_name",
        "contributor_designation",
        "contributor_department",
        "contributor_country",
    )
    changed = []
    for field in updatable:
        if field in body and body[field] is not None:
            val = body[field]
            if field in ("filing_date", "grant_date", "published_date") and isinstance(val, str):
                from datetime import datetime as _dt
                from app.services.extraction import normalize_date

                stripped = val.strip()
                if not stripped:
                    val = None
                else:
                    parsed_d = normalize_date(stripped)
                    if parsed_d is None:
                        raise PortalError(
                            message=f"Invalid date format for {field}: {stripped}",
                            error_code="VALIDATION_ERROR",
                            status_code=422,
                        )
                    val = _dt.combine(parsed_d, _dt.min.time()) if field == "filing_date" else parsed_d
            setattr(record, field, val)
            changed.append(field)

    await db.commit()

    log_audit(
        actor=user_id,
        action="IP_RECORD_UPDATED",
        target_type="ip_record",
        target_id=record_id,
        status="updated",
        after={"fields": changed},
    )

    return _record_to_dict(record)
