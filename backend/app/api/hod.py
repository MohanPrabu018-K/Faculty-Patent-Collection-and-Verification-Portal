from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_department_scope, require_hod_admin
from app.core.database import get_async_session
from app.core.exceptions import AuthorizationError, NotFoundError, PortalError
from app.core.logging import log_audit
from app.services.export_renderers import api_date_only
from app.models.base import (
    AssociationRequest,
    AuditLog,
    ConflictCase,
    Department,
    Designation,
    DuplicateCase,
    IpFile,
    IpRecord,
    Notification,
    User,
)

router = APIRouter(prefix="/api/v1/hod", tags=["hod"], dependencies=[Depends(require_hod_admin)])


def _ensure_department(user: dict) -> str:
    dept = user.get("department_id")
    if not dept:
        raise PortalError(message="HOD admin account is missing department scope", error_code="AUTHORIZATION_ERROR", status_code=403)
    return dept


async def _record_display_map(db: AsyncSession, record_ids: list[str]) -> dict[str, dict]:
    """User-facing display info for records (Bugs 4+5).

    Returns {record_id: {title, number, filename, display_name}} using only
    persisted data — never fabricated. display_name prefers the actual
    uploaded filename, then title, then identifier number (never the raw
    UUID as the primary user-facing identifier).
    """
    ids = sorted({i for i in record_ids if i})
    if not ids:
        return {}
    recs = (await db.execute(select(IpRecord).where(IpRecord.id.in_(ids)))).scalars().all()
    files = (
        await db.execute(
            select(IpFile)
            .where(IpFile.ip_record_id.in_(ids))
            .order_by(IpFile.created_at.desc())
        )
    ).scalars().all()
    first_file: dict[str, str] = {}
    for f in files:
        first_file.setdefault(f.ip_record_id, f.original_filename)
    out: dict[str, dict] = {}
    for r in recs:
        number = r.patent_number or r.design_number or r.application_number or r.serial_number
        out[r.id] = {
            "title": r.title,
            "number": number,
            "filename": first_file.get(r.id),
            "display_name": first_file.get(r.id) or r.title or number,
        }
    return out


@router.get("/dashboard", status_code=status.HTTP_200_OK)
async def dashboard(current_user: dict = Depends(get_current_user), db: AsyncSession = Depends(get_async_session)):
    department_id = _ensure_department(current_user)
    hod_user_id = current_user.get("id") or ""
    visible_ids = sorted(await _hod_visible_record_ids(db, hod_user_id, department_id) or set())

    # Group 1: User counts — single query with filter
    total_faculty = (await db.execute(
        select(func.count()).select_from(User).where(User.role == "faculty", User.department_id == department_id)
    )).scalar_one()

    if visible_ids:
        ip_row = (await db.execute(
            select(
                func.count().label("total"),
                func.count().filter(IpRecord.verification_status == "VERIFIED").label("verified"),
                func.count().filter(IpRecord.processing_status.in_(["PENDING", "QUEUED", "PROCESSING", "AWAITING_REVIEW"])).label("pending"),
                func.count().filter(IpRecord.processing_status == "FAILED").label("rejected"),
            ).where(IpRecord.id.in_(visible_ids))
        )).one()
        conflicts = (await db.execute(
            select(func.count()).select_from(ConflictCase).where(
                ConflictCase.ip_record_id.in_(visible_ids),
                ConflictCase.status == "OPEN",
            )
        )).scalar_one()
        duplicates = (await db.execute(
            select(func.count()).select_from(DuplicateCase).where(
                or_(
                    DuplicateCase.ip_record_id_1.in_(visible_ids),
                    DuplicateCase.ip_record_id_2.in_(visible_ids),
                ),
                DuplicateCase.status == "OPEN",
            )
        )).scalar_one()
        pending_associations = (await db.execute(
            select(func.count()).select_from(AssociationRequest).where(
                AssociationRequest.status == "PENDING",
                AssociationRequest.ip_record_id.in_(visible_ids),
            )
        )).scalar_one()
        total_docs, verified_cnt, pending_cnt, rejected_cnt = ip_row.total, ip_row.verified, ip_row.pending, ip_row.rejected
    else:
        total_docs = verified_cnt = pending_cnt = rejected_cnt = conflicts = duplicates = pending_associations = 0

    return {
        "department_id": department_id,
        "kpis": {
            "total_faculty": total_faculty,
            "total_documents": total_docs,
            "verified": verified_cnt,
            "pending": pending_cnt,
            "rejected": rejected_cnt,
            "requires_approval": 0,
            "conflicts": conflicts,
            "duplicates": duplicates,
            "pending_associations": pending_associations,
        },
    }


@router.get("/faculty", status_code=status.HTTP_200_OK)
async def faculty(current_user: dict = Depends(get_current_user), search: str | None = Query(None), db: AsyncSession = Depends(get_async_session)):
    department_id = _ensure_department(current_user)
    query = select(User).where(User.role == "faculty", User.department_id == department_id)
    if search:
        like = f"%{search}%"
        query = query.where(or_(User.full_name.ilike(like), User.email.ilike(like), User.faculty_id.ilike(like)))
    rows = (await db.execute(query.order_by(User.full_name.asc()))).scalars().all()

    desig_map = {
        d.id: (d.name or d.title)
        for d in (await db.execute(select(Designation))).scalars().all()
    }

    # Single grouped query for all counts instead of N+1 per-faculty queries
    user_ids = [u.id for u in rows]
    counts_map: dict[str, dict] = {}
    if user_ids:
        base = (
            select(
                IpRecord.uploader_id,
                func.count().label("total"),
                func.count().filter(IpRecord.verification_status == "VERIFIED").label("verified"),
                func.count().filter(IpRecord.processing_status.in_(["PENDING", "QUEUED", "PROCESSING", "AWAITING_REVIEW"])).label("pending"),
                func.count().filter(IpRecord.processing_status == "FAILED").label("rejected"),
                func.count().filter(IpRecord.ip_type == "PATENT").label("patents"),
            )
            .where(IpRecord.uploader_id.in_(user_ids))
            .group_by(IpRecord.uploader_id)
        )
        for row in (await db.execute(base)).all():
            counts_map[row.uploader_id] = {
                "documents": row.total,
                "verified": row.verified,
                "pending": row.pending,
                "rejected": row.rejected,
                "patents": row.patents,
            }

    empty_counts = {"documents": 0, "patents": 0, "verified": 0, "pending": 0, "rejected": 0}
    out = []
    for u in rows:
        out.append({
            "id": u.id,
            "faculty_id": u.faculty_id,
            "full_name": u.full_name,
            "email": u.email,
            "department_id": u.department_id,
            "designation_id": u.designation_id,
            "designation_name": desig_map.get(u.designation_id),
            "is_active": u.is_active,
            "counts": counts_map.get(u.id, empty_counts),
        })
    return {"faculty": out, "count": len(out), "department_id": department_id}


async def _hod_visible_record_ids(db: AsyncSession, hod_user_id: str, department_id: str) -> set[str] | None:
    """Record ids an HOD may see (exact business rule).

    Returns None when the HOD's department has no represented records at all
    (caller then returns empty). A record is visible when EITHER:
    (a) a live (non-terminal) association/review request is addressed to this
        HOD — covers legacy in-flight HOD associations and new HOD reviews; OR
    (b) the record is past the faculty stage (association-complete,
        VERIFIED, GRANTED, REJECTED) AND this HOD's department is among the
        record's represented departments (uploader/contributor departments or
        the record department).
    Records still in faculty association are NEVER visible: HODs must not see
    the patent before all required faculty accept.
    """
    from app.api.associations import _represented_department_ids

    live_req_rows = (
        await db.execute(
            select(AssociationRequest.ip_record_id).where(
                or_(
                    AssociationRequest.target_faculty_id == hod_user_id,
                    AssociationRequest.recipient_id == hod_user_id,
                ),
                AssociationRequest.status.in_(("PENDING", "CLARIFICATION_REQUESTED", "ADMIN_REVIEW")),
            )
        )
    ).scalars().all()
    visible = {rid for rid in live_req_rows if rid}
    review_rows = (
        await db.execute(
            select(IpRecord).where(
                IpRecord.workflow_state.in_((
                    "FACULTY_ASSOCIATION_COMPLETE",
                    "HOD_REVIEW_PENDING",
                    "HOD_REVIEW_IN_PROGRESS",
                    "SUPER_ADMIN_GRANT_PENDING",
                    "VERIFIED", "GRANTED", "REJECTED",
                ))
            )
        )
    ).scalars().all()
    for rec in review_rows:
        if rec.department_id == department_id:
            visible.add(rec.id)
            continue
        try:
            represented = await _represented_department_ids(db, rec)
        except Exception:
            represented = []
        if department_id in represented:
            visible.add(rec.id)
    return visible


@router.get("/documents", status_code=status.HTTP_200_OK)
async def documents(
    current_user: dict = Depends(get_current_user),
    status_filter: str | None = Query(None, alias="status"),
    ip_type: str | None = Query(None),
    search: str | None = Query(None),
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_async_session),
):
    department_id = _ensure_department(current_user)
    hod_user_id = current_user.get("id") or ""
    visible_ids = await _hod_visible_record_ids(db, hod_user_id, department_id)
    if not visible_ids:
        return {"documents": [], "total": 0, "page": page, "per_page": per_page, "total_pages": 0}
    query = select(IpRecord, User.full_name, User.faculty_id).join(User, User.id == IpRecord.uploader_id).where(IpRecord.id.in_(sorted(visible_ids)))
    count_query = select(func.count()).select_from(IpRecord).where(IpRecord.id.in_(sorted(visible_ids)))
    if status_filter:
        cond = or_(
            cast(IpRecord.processing_status, String) == status_filter,
            cast(IpRecord.verification_status, String) == status_filter,
            IpRecord.workflow_state == status_filter,
        )
        query = query.where(cond)
        count_query = count_query.where(cond)
    if ip_type:
        query = query.where(IpRecord.ip_type == ip_type)
        count_query = count_query.where(IpRecord.ip_type == ip_type)
    if search:
        like = f"%{search}%"
        cond = or_(IpRecord.title.ilike(like), IpRecord.patent_number.ilike(like), IpRecord.design_number.ilike(like), IpRecord.application_number.ilike(like))
        query = query.where(cond)
        count_query = count_query.where(cond)

    total = (await db.execute(count_query)).scalar_one()
    rows = (await db.execute(query.order_by(IpRecord.created_at.desc()).offset((page - 1) * per_page).limit(per_page))).all()
    rec_ids = [r[0].id for r in rows]
    # Bug 5: user-facing document name (persisted filename/title/number).
    display_map = await _record_display_map(db, rec_ids)
    dup_ids = set()
    conf_ids = set()
    if rec_ids:
        dup_ids = {
            rid
            for row in (await db.execute(select(DuplicateCase.ip_record_id_1, DuplicateCase.ip_record_id_2).where(or_(DuplicateCase.ip_record_id_1.in_(rec_ids), DuplicateCase.ip_record_id_2.in_(rec_ids))))).all()
            for rid in row
            if rid in rec_ids
        }
        conf_ids = {r for (r,) in (await db.execute(select(ConflictCase.ip_record_id).where(ConflictCase.ip_record_id.in_(rec_ids)))).all()}

    return {
        "documents": [
            {
                "id": r.id,
                "title": r.title,
                "document_name": (display_map.get(r.id) or {}).get("display_name"),
                "document_filename": (display_map.get(r.id) or {}).get("filename"),
                "ip_type": r.ip_type,
                "patent_number": r.patent_number,
                "design_number": r.design_number,
                "application_number": r.application_number,
                "grant_date": api_date_only(r.grant_date),
                "certificate_date": api_date_only(r.certificate_date),
                "registration_date": r.registration_date.isoformat() if r.registration_date else None,
                "uploader_id": r.uploader_id,
                "faculty_name": fname,
                "faculty_id": fid,
                "processing_status": r.processing_status,
                "verification_status": r.verification_status,
                "workflow_state": r.workflow_state,
                "has_duplicate": r.id in dup_ids,
                "has_conflict": r.id in conf_ids,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for (r, fname, fid) in rows
        ],
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": (total + per_page - 1) // per_page,
    }


@router.get("/duplicates", status_code=status.HTTP_200_OK)
async def duplicates(current_user: dict = Depends(get_current_user), db: AsyncSession = Depends(get_async_session)):
    department_id = _ensure_department(current_user)
    dept_ids = select(IpRecord.id).where(IpRecord.department_id == department_id)
    query = (
        select(DuplicateCase)
        .where(or_(DuplicateCase.ip_record_id_1.in_(dept_ids), DuplicateCase.ip_record_id_2.in_(dept_ids)))
        .order_by(DuplicateCase.detected_at.desc())
    )
    rows = (await db.execute(query)).scalars().unique().all()
    # Bugs 4+5: resolve persisted document names for both sides of each case
    # so the UI never shows a raw UUID as the primary identifier.
    pair_ids = [d.ip_record_id_1 for d in rows] + [d.ip_record_id_2 for d in rows]
    display_map = await _record_display_map(db, pair_ids)
    return {
        "duplicates": [
            {
                "id": d.id,
                "status": d.status,
                "confidence": d.confidence,
                "detection_method": d.detection_method,
                "detected_by": d.detected_by,
                "ip_record_id_1": d.ip_record_id_1,
                "ip_record_id_2": d.ip_record_id_2,
                "record_1": display_map.get(d.ip_record_id_1),
                "record_2": display_map.get(d.ip_record_id_2),
                "kept_record_id": d.kept_record_id,
                "resolution_notes": d.resolution_notes,
                "detected_at": d.detected_at.isoformat() if d.detected_at else None,
                "resolved_at": d.resolved_at.isoformat() if d.resolved_at else None,
            }
            for d in rows
        ],
        "count": len(rows),
        "department_id": department_id,
    }


@router.get("/conflicts", status_code=status.HTTP_200_OK)
async def conflicts(current_user: dict = Depends(get_current_user), db: AsyncSession = Depends(get_async_session)):
    department_id = _ensure_department(current_user)
    rows = (await db.execute(select(ConflictCase).where(ConflictCase.ip_record_id.in_(select(IpRecord.id).where(IpRecord.department_id == department_id))).order_by(ConflictCase.created_at.desc()))).scalars().all()
    # Bug 5: persisted document name for the review table.
    display_map = await _record_display_map(db, [c.ip_record_id for c in rows])
    return {
        "conflicts": [
            {
                "id": c.id,
                "ip_record_id": c.ip_record_id,
                "record": display_map.get(c.ip_record_id),
                "conflict_type": c.conflict_type,
                "field_name": c.field_name,
                "severity": c.severity,
                "status": c.status,
                "description": c.description,
                "resolution_notes": c.resolution_notes,
                "created_at": c.created_at.isoformat() if c.created_at else None,
                "resolved_at": c.resolved_at.isoformat() if c.resolved_at else None,
            }
            for c in rows
        ],
        "count": len(rows),
        "department_id": department_id,
    }


@router.get("/reports", status_code=status.HTTP_200_OK)
async def reports(current_user: dict = Depends(get_current_user), db: AsyncSession = Depends(get_async_session)):
    department_id = _ensure_department(current_user)
    hod_user_id = current_user.get("id") or ""
    visible_ids = sorted(await _hod_visible_record_ids(db, hod_user_id, department_id) or set())
    total_faculty = (await db.execute(select(func.count()).select_from(User).where(User.role == "faculty", User.department_id == department_id))).scalar_one()

    if not visible_ids:
        return {
            "department_id": department_id,
            "summary": {
                "total_documents": 0,
                "total_faculty": total_faculty,
                "verified": 0,
                "pending": 0,
                "rejected": 0,
                "duplicates_open": 0,
                "conflicts_open": 0,
            },
            "by_type": {},
            "by_verification": {},
            "by_workflow": {},
            "by_year": {},
            "upload_trend": [],
        }

    scope = IpRecord.id.in_(visible_ids)
    base = select(func.count()).select_from(IpRecord).where(scope)
    total_docs = (await db.execute(base)).scalar_one()
    verified = (await db.execute(base.where(IpRecord.verification_status == "VERIFIED"))).scalar_one()
    pending = (await db.execute(base.where(IpRecord.processing_status.in_(["PENDING", "QUEUED", "PROCESSING", "AWAITING_REVIEW"])))).scalar_one()
    rejected = (await db.execute(base.where(IpRecord.processing_status == "FAILED"))).scalar_one()

    by_type = {row[0]: row[1] for row in (await db.execute(select(IpRecord.ip_type, func.count()).where(scope).group_by(IpRecord.ip_type))).all()}
    by_verification = {row[0]: row[1] for row in (await db.execute(select(IpRecord.verification_status, func.count()).where(scope).group_by(IpRecord.verification_status))).all()}
    by_workflow = {row[0]: row[1] for row in (await db.execute(select(IpRecord.workflow_state, func.count()).where(scope).group_by(IpRecord.workflow_state))).all()}
    year_expr = func.extract("year", IpRecord.created_at)
    by_year = {str(int(row[0])): row[1] for row in (await db.execute(select(year_expr, func.count()).where(scope).group_by(year_expr))).all() if row[0] is not None}
    month_expr = func.date_trunc("month", IpRecord.created_at)
    trend = [
        {"date": str(row[0]), "value": row[1]}
        for row in (await db.execute(select(month_expr, func.count()).where(scope).group_by(month_expr).order_by(month_expr))).all()
    ]

    duplicates_open = (await db.execute(select(func.count()).select_from(DuplicateCase).where(or_(DuplicateCase.ip_record_id_1.in_(visible_ids), DuplicateCase.ip_record_id_2.in_(visible_ids)), DuplicateCase.status == "OPEN"))).scalar_one()
    conflicts_open = (await db.execute(select(func.count()).select_from(ConflictCase).where(ConflictCase.ip_record_id.in_(visible_ids), ConflictCase.status == "OPEN"))).scalar_one()

    return {
        "department_id": department_id,
        "summary": {
            "total_documents": total_docs,
            "total_faculty": total_faculty,
            "verified": verified,
            "pending": pending,
            "rejected": rejected,
            "duplicates_open": duplicates_open,
            "conflicts_open": conflicts_open,
        },
        "by_type": by_type,
        "by_verification": by_verification,
        "by_workflow": by_workflow,
        "by_year": by_year,
        "upload_trend": trend,
    }


@router.get("/audit", status_code=status.HTTP_200_OK)
async def audit(current_user: dict = Depends(get_current_user), db: AsyncSession = Depends(get_async_session), page: int = Query(1, ge=1), per_page: int = Query(25, ge=1, le=100)):
    department_id = _ensure_department(current_user)
    dept_record_ids = select(IpRecord.id).where(IpRecord.department_id == department_id)
    dept_faculty_ids = select(User.id).where(User.department_id == department_id)
    scope = or_(
        AuditLog.entity_id.in_(dept_record_ids),
        AuditLog.target_id.in_(dept_record_ids),
        AuditLog.actor_id.in_(dept_faculty_ids),
    )
    total = (await db.execute(select(func.count()).select_from(AuditLog).where(scope))).scalar_one()
    rows = (await db.execute(select(AuditLog).where(scope).order_by(AuditLog.created_at.desc()).offset((page - 1) * per_page).limit(per_page))).scalars().all()
    # Bug 4 (HOD audit readability): resolve human-readable names for actors
    # and patent/IP entities. Raw UUIDs stay in the payload (secondary traceability
    # preserved) but are never the primary display.
    actor_ids = sorted({r.actor_id for r in rows if r.actor_id})
    actors = (
        {
            u.id: u
            for u in (
                await db.execute(select(User).where(User.id.in_(actor_ids)))
            ).scalars().all()
        }
        if actor_ids
        else {}
    )
    record_entity_ids = [
        r.entity_id for r in rows
        if r.entity_type == "ip_record" and r.entity_id
    ] + [
        r.target_id for r in rows
        if r.target_type == "ip_record" and r.target_id
    ]
    user_entity_ids = [
        r.entity_id for r in rows
        if r.entity_type in ("user", "faculty") and r.entity_id
    ]
    display_map = await _record_display_map(db, record_entity_ids)
    entity_users = (
        {
            u.id: u
            for u in (
                await db.execute(select(User).where(User.id.in_(sorted(set(user_entity_ids)))))
            ).scalars().all()
        }
        if user_entity_ids
        else {}
    )

    def _actor(aid: str | None):
        u = actors.get(aid) if aid else None
        return {
            "id": aid,
            "full_name": u.full_name if u else None,
            "faculty_id": u.faculty_id if u else None,
        }

    def _entity(etype: str | None, eid: str | None):
        if not eid:
            return {"type": etype, "id": eid, "display_name": None}
        if etype == "ip_record":
            info = display_map.get(eid) or {}
            return {
                "type": etype,
                "id": eid,
                "display_name": info.get("display_name"),
                "title": info.get("title"),
            }
        if etype in ("user", "faculty"):
            u = entity_users.get(eid)
            return {
                "type": etype,
                "id": eid,
                "display_name": u.full_name if u else None,
                "faculty_id": u.faculty_id if u else None,
            }
        return {"type": etype, "id": eid, "display_name": None}

    return {
        "audit_entries": [
            {
                "id": r.id,
                "action": r.action,
                "actor_id": r.actor_id,
                "actor": _actor(r.actor_id),
                "entity_type": r.entity_type,
                "entity_id": r.entity_id,
                "entity": _entity(r.entity_type, r.entity_id),
                "target_id": r.target_id,
                "previous_value": r.previous_value,
                "new_value": r.new_value,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ],
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": (total + per_page - 1) // per_page,
    }


@router.post("/reminders", status_code=status.HTTP_403_FORBIDDEN)
async def reminders(current_user: dict = Depends(get_current_user)):
    raise AuthorizationError(
        "HOD accounts are strictly read-only and cannot perform mutations"
    )


