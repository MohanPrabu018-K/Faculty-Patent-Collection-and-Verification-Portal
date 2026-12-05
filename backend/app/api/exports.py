"""Legacy exports module aligned to standardized PDF/Excel-only scoped handlers."""
from __future__ import annotations

import io
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, status
from fastapi.responses import JSONResponse, StreamingResponse

from app.api.deps import get_current_user
from app.api.search_analytics_exports import _EXPORT_FILENAME_EXT, _job_owned, _scoped_export_filters
from app.core.exceptions import AuthorizationError
from app.services.search_analytics import ExportFormat, create_export_job, get_export_service

router = APIRouter(prefix="/api/v1/exports", tags=["exports"])


@router.post("/", status_code=status.HTTP_202_ACCEPTED)
async def create_export_job_route(
    request: Request,
    format: str = Query("pdf", pattern="^(pdf|excel)$"),
    current_user: dict = Depends(get_current_user),
) -> dict[str, Any]:
    try:
        body = await request.json()
    except Exception:
        body = {}
    filters = body.get("filters", {}) if isinstance(body, dict) else {}
    selected_fields = body.get("selected_fields") if isinstance(body, dict) else None
    if selected_fields:
        filters["selected_fields"] = selected_fields
    scoped = _scoped_export_filters(current_user, filters)
    job = await create_export_job(
        ExportFormat(format),
        scoped,
        current_user.get("id"),
        user_role=current_user.get("role", "faculty"),
        user_department_id=current_user.get("department_id"),
    )
    return {
        "job_id": job.id,
        "format": job.format.value,
        "status": job.status,
        "created_at": job.created_at.isoformat(),
    }


@router.get("/{job_id}", status_code=status.HTTP_200_OK)
async def get_export_status(job_id: str, current_user: dict = Depends(get_current_user)) -> Any:
    service = get_export_service()
    job = await service.get_job_status(job_id)
    if not job:
        return JSONResponse(status_code=404, content={"error": "EXPORT_NOT_FOUND", "message": "Export job not found"})
    if not _job_owned(job, current_user):
        raise AuthorizationError("Not authorized to view this export job")
    return {k: v for k, v in job.items() if k != "file_data"}


@router.get("/{job_id}/download", status_code=status.HTTP_200_OK)
async def download_export(job_id: str, current_user: dict = Depends(get_current_user)) -> Any:
    service = get_export_service()
    job = await service.get_job_status(job_id)
    if not job:
        return JSONResponse(status_code=404, content={"error": "EXPORT_NOT_FOUND", "message": "Export job not found"})
    if not _job_owned(job, current_user):
        raise AuthorizationError("Not authorized to download this export")
    file_data = await service.get_file(job_id)
    if not file_data:
        return JSONResponse(status_code=404, content={"error": "FILE_NOT_FOUND", "message": "Export file not found"})
    fmt = job.get("format", "pdf")
    filename = f"export_{job_id}.{_EXPORT_FILENAME_EXT.get(fmt, 'pdf')}"
    media_types = {
        "excel": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "pdf": "application/pdf",
    }
    return StreamingResponse(
        io.BytesIO(file_data),
        media_type=media_types.get(fmt, "application/pdf"),
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
