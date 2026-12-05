from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from sqlalchemy import and_, func, or_, select, union
from sqlalchemy.orm import selectinload

from app.core.database import get_async_session_context
from app.models.base import Department, IpContributor, IpRecord, User, VerificationAttempt
from app.services.export_renderers import ExportRecordRow, api_date_only, render_pdf, render_xlsx

_CONFIRMED_CONTRIB_STATUSES = ("CONFIRMED", "CONFIRMED_INTERNAL", "ACCEPTED", "APPROVED")


def _represented_dept_clause(department_id: str):
    """Records belonging to ``department_id`` directly or via a confirmed internal contributor."""
    contrib_record_ids = (
        select(IpContributor.ip_record_id)
        .join(User, User.id == IpContributor.user_id)
        .where(
            IpContributor.is_external.is_(False),
            IpContributor.match_status.in_(_CONFIRMED_CONTRIB_STATUSES),
            User.department_id == department_id,
        )
    )
    return or_(
        IpRecord.department_id == department_id,
        IpRecord.id.in_(contrib_record_ids),
    )


def _department_record_links_subquery():
    """Deduplicated ``(department_id, canonical_key, verification_status)`` relation.

    Attributes each canonical record once per represented internal department
    (direct record department or confirmed non-external internal contributor
    department) while mapping genuinely department-less records to ``None``.
    """
    canonical_key = func.coalesce(IpRecord.master_ip_id, IpRecord.id)
    direct = (
        select(
            IpRecord.department_id.label("department_id"),
            canonical_key.label("ckey"),
            IpRecord.verification_status.label("ver_status"),
        )
        .select_from(IpRecord)
        .where(IpRecord.department_id.is_not(None))
    )
    contrib = (
        select(
            User.department_id.label("department_id"),
            canonical_key.label("ckey"),
            IpRecord.verification_status.label("ver_status"),
        )
        .select_from(IpRecord)
        .join(IpContributor, IpContributor.ip_record_id == IpRecord.id)
        .join(User, User.id == IpContributor.user_id)
        .where(
            IpContributor.is_external.is_(False),
            IpContributor.match_status.in_(_CONFIRMED_CONTRIB_STATUSES),
            User.department_id.is_not(None),
        )
    )
    internal_contrib_record_ids = (
        select(IpContributor.ip_record_id)
        .join(User, User.id == IpContributor.user_id)
        .where(
            IpContributor.is_external.is_(False),
            IpContributor.match_status.in_(_CONFIRMED_CONTRIB_STATUSES),
            User.department_id.is_not(None),
        )
    )
    unassigned = (
        select(
            IpRecord.department_id.label("department_id"),
            canonical_key.label("ckey"),
            IpRecord.verification_status.label("ver_status"),
        )
        .select_from(IpRecord)
        .where(
            IpRecord.department_id.is_(None),
            ~IpRecord.id.in_(internal_contrib_record_ids),
        )
    )
    return union(direct, contrib, unassigned).subquery("dept_record_links")


class SearchSortField(Enum):
    RELEVANCE = "relevance"
    DATE_DESC = "date_desc"
    DATE_ASC = "date_asc"
    TITLE = "title"
    FACULTY = "faculty"
    VERIFICATION_STATUS = "verification_status"


@dataclass
class SearchFilters:
    query: str | None = None
    ip_type: str | None = None
    patent_number: str | None = None
    design_number: str | None = None
    application_number: str | None = None
    title: str | None = None
    faculty_name: str | None = None
    faculty_id: str | None = None
    institution: str | None = None
    department_id: str | None = None
    designation_id: str | None = None
    date_from: str | None = None
    date_to: str | None = None
    verification_status: str | None = None
    processing_status: str | None = None
    uploader_id: str | None = None
    has_associations: bool | None = None
    is_collaborative: bool | None = None


@dataclass
class SearchResult:
    id: str
    ip_type: str
    patent_number: str | None = None
    design_number: str | None = None
    application_number: str | None = None
    title: str | None = None
    applicant: str | None = None
    inventors: list[str] = field(default_factory=list)
    filing_date: str | None = None
    registration_date: str | None = None
    certificate_date: str | None = None
    grant_date: str | None = None
    verification_status: str = ""
    processing_status: str = ""
    faculty_name: str | None = None
    faculty_id: str | None = None
    department: str | None = None
    institution: str | None = None
    contributor_count: int = 0
    is_collaborative: bool = False
    created_at: str | None = None
    score: float = 1.0


@dataclass
class SearchResponse:
    results: list[SearchResult]
    total: int
    page: int
    per_page: int
    total_pages: int
    query_time_ms: float
    facets: dict[str, dict[str, int]] = field(default_factory=dict)


@dataclass
class TimeSeriesPoint:
    date: str
    value: int


@dataclass
class AnalyticsOverview:
    total_faculty: int
    active_faculty: int
    total_ip_records: int
    verified_records: int
    pending_verification: int
    pending_processing: int
    by_ip_type: dict[str, int]
    by_verification_status: dict[str, int]
    by_processing_status: dict[str, int]
    by_department: dict[str, int]
    by_year: dict[str, int]
    collaborative_records: int
    external_contributions: int
    upload_trend: list[TimeSeriesPoint]
    verification_trend: list[TimeSeriesPoint]


@dataclass
class FacultyAnalytics:
    faculty_id: str
    faculty_name: str
    total_records: int
    verified_records: int
    pending_records: int
    by_ip_type: dict[str, int]
    by_year: dict[str, int]
    collaborative_count: int
    external_collaborations: int


@dataclass
class DepartmentAnalytics:
    department_id: str
    department_name: str
    total_faculty: int
    total_records: int
    verified_records: int
    by_ip_type: dict[str, int]
    by_year: dict[str, int]


class ExportFormat(Enum):
    EXCEL = "excel"
    PDF = "pdf"


@dataclass
class ExportJob:
    id: str
    format: ExportFormat
    filters: dict[str, Any]
    status: str
    created_at: datetime
    completed_at: datetime | None = None
    file_path: str | None = None
    error: str | None = None
    record_count: int = 0


class SearchService:
    async def search(self, filters: SearchFilters, page: int = 1, per_page: int = 20, sort_by: SearchSortField = SearchSortField.RELEVANCE, sort_order: str = "desc", user_role: str = "faculty", user_id: str | None = None) -> SearchResponse:
        start = time.time()
        async with get_async_session_context() as session:
            # join(User) drives the faculty_name/faculty_id filters; selectinload
            # eagerly fetches the relationships read while building SearchResult
            # (async lazy-loading outside a greenlet raises greenlet_spawn errors).
            query = (
                select(IpRecord)
                .join(User, User.id == IpRecord.uploader_id)
                .options(selectinload(IpRecord.uploader), selectinload(IpRecord.department))
            )
            count_query = select(func.count()).select_from(IpRecord).join(User, User.id == IpRecord.uploader_id)
            clauses = []
            if filters.query:
                like = f"%{filters.query.strip()}%"
                clauses.append(
                    or_(
                        IpRecord.title.ilike(like),
                        IpRecord.applicant.ilike(like),
                        IpRecord.patentee.ilike(like),
                        IpRecord.contributor_name.ilike(like),
                        IpRecord.patent_number.ilike(like),
                        IpRecord.design_number.ilike(like),
                        IpRecord.application_number.ilike(like),
                        IpRecord.serial_number.ilike(like),
                        User.full_name.ilike(like),
                    )
                )
            if user_role == "faculty" and user_id:
                from app.api.faculty import _faculty_record_scope

                clauses.append(_faculty_record_scope(user_id))
            elif user_role == "hod_admin":
                from app.api.hod import _hod_visible_record_ids

                visible_ids = await _hod_visible_record_ids(
                    session,
                    str(user_id or ""),
                    str(filters.department_id or ""),
                )
                if not visible_ids:
                    return SearchResponse(
                        results=[],
                        total=0,
                        page=page,
                        per_page=per_page,
                        total_pages=0,
                        query_time_ms=round((time.time() - start) * 1000, 2),
                        facets={},
                    )
                clauses.append(IpRecord.id.in_(sorted(visible_ids)))
            else:
                if filters.faculty_id:
                    clauses.append(User.faculty_id == filters.faculty_id)
                if filters.department_id:
                    clauses.append(_represented_dept_clause(filters.department_id))
            if filters.uploader_id:
                clauses.append(IpRecord.uploader_id == filters.uploader_id)
            if filters.ip_type:
                clauses.append(IpRecord.ip_type == filters.ip_type)
            if filters.patent_number:
                clauses.append(IpRecord.patent_number.ilike(f"%{filters.patent_number}%"))
            if filters.design_number:
                clauses.append(IpRecord.design_number.ilike(f"%{filters.design_number}%"))
            if filters.application_number:
                clauses.append(IpRecord.application_number.ilike(f"%{filters.application_number}%"))
            if filters.title:
                clauses.append(IpRecord.title.ilike(f"%{filters.title}%"))
            if filters.faculty_name:
                clauses.append(User.full_name.ilike(f"%{filters.faculty_name}%"))
            if filters.designation_id:
                clauses.append(IpRecord.designation_id == filters.designation_id)
            if filters.verification_status:
                clauses.append(IpRecord.verification_status == filters.verification_status)
            if filters.processing_status:
                clauses.append(IpRecord.processing_status == filters.processing_status)
            if filters.date_from:
                clauses.append(IpRecord.created_at >= datetime.fromisoformat(filters.date_from))
            if filters.date_to:
                clauses.append(IpRecord.created_at <= datetime.fromisoformat(filters.date_to))
            if clauses:
                query = query.where(and_(*clauses))
                count_query = count_query.where(and_(*clauses))
            if sort_by == SearchSortField.DATE_ASC:
                query = query.order_by(IpRecord.created_at.asc())
            elif sort_by == SearchSortField.TITLE:
                query = query.order_by(IpRecord.title.asc())
            else:
                query = query.order_by(IpRecord.created_at.desc())
            total = (await session.execute(count_query)).scalar_one()
            rows = (await session.execute(query.offset((page - 1) * per_page).limit(per_page))).scalars().all()

            # One grouped query for contributor counts instead of N per-row queries.
            page_ids = [r.id for r in rows]
            counts: dict[str, int] = {}
            if page_ids:
                counts = {
                    rid: cnt
                    for rid, cnt in (
                        await session.execute(
                            select(IpContributor.ip_record_id, func.count())
                            .where(IpContributor.ip_record_id.in_(page_ids))
                            .group_by(IpContributor.ip_record_id)
                        )
                    ).all()
                }

            results = []
            for record in rows:
                contributor_count = counts.get(record.id, 0)
                results.append(SearchResult(id=record.id, ip_type=record.ip_type, patent_number=record.patent_number, design_number=record.design_number, application_number=record.application_number, title=record.title, applicant=record.applicant, filing_date=record.filing_date.isoformat() if record.filing_date else None, registration_date=record.registration_date.isoformat() if record.registration_date else None, certificate_date=api_date_only(record.certificate_date), grant_date=api_date_only(record.grant_date), verification_status=record.verification_status, processing_status=record.processing_status, faculty_name=record.uploader.full_name if record.uploader else None, faculty_id=record.uploader.faculty_id if record.uploader else None, department=record.department.name if record.department else None, institution=None, contributor_count=contributor_count, is_collaborative=contributor_count > 1, created_at=record.created_at.isoformat() if record.created_at else None, score=1.0))
            return SearchResponse(results=results, total=total, page=page, per_page=per_page, total_pages=(total + per_page - 1) // per_page, query_time_ms=round((time.time() - start) * 1000, 2), facets={})

    async def get_suggestions(
        self,
        query: str,
        limit: int = 10,
        user_role: str = "super_admin",
        user_id: str | None = None,
        department_id: str | None = None,
    ) -> list[str]:
        async with get_async_session_context() as session:
            stmt = select(IpRecord.title).where(IpRecord.title.ilike(f"%{query}%"))
            if user_role == "faculty" and user_id:
                from app.api.faculty import _faculty_record_scope

                stmt = stmt.where(_faculty_record_scope(user_id))
            elif user_role == "hod_admin":
                from app.api.hod import _hod_visible_record_ids

                visible_ids = await _hod_visible_record_ids(
                    session,
                    str(user_id or ""),
                    str(department_id or ""),
                )
                if not visible_ids:
                    return []
                stmt = stmt.where(IpRecord.id.in_(sorted(visible_ids)))
            rows = await session.execute(stmt.order_by(IpRecord.created_at.desc()).limit(limit))
            return [row[0] for row in rows.all() if row[0]]


class AnalyticsService:
    async def get_overview(self, date_from: str | None = None, date_to: str | None = None) -> AnalyticsOverview:
        async with get_async_session_context() as session:
            # --- Query 1: User counts (2 values from 1 query) ---
            user_row = (await session.execute(
                select(
                    func.count().label("total_faculty"),
                    func.count().filter(User.is_active.is_(True)).label("active_faculty"),
                ).where(User.role == "faculty")
            )).one()

            # --- Query 2: IpRecord counts (4 values from 1 query) ---
            canonical_key = func.coalesce(IpRecord.master_ip_id, IpRecord.id)
            ip_row = (await session.execute(
                select(
                    func.count(func.distinct(canonical_key)).label("total_ip_records"),
                    func.count(func.distinct(canonical_key)).filter(IpRecord.verification_status == "VERIFIED").label("verified_records"),
                    func.count(func.distinct(canonical_key)).filter(IpRecord.verification_status.in_(["UNVERIFIED", "VERIFICATION_REQUIRED"])).label("pending_verification"),
                    func.count(func.distinct(canonical_key)).filter(IpRecord.processing_status.in_(["PENDING", "QUEUED", "PROCESSING"])).label("pending_processing"),
                )
            )).one()

            # --- Query 3-7: GROUP BY queries (canonical_key avoids double-counting linked records) ---
            by_ip_type = {row[0]: row[1] for row in (await session.execute(
                select(IpRecord.ip_type, func.count(func.distinct(canonical_key))).group_by(IpRecord.ip_type)
            )).all()}

            by_verification_status = {row[0]: row[1] for row in (await session.execute(
                select(IpRecord.verification_status, func.count(func.distinct(canonical_key))).group_by(IpRecord.verification_status)
            )).all()}

            by_processing_status = {row[0]: row[1] for row in (await session.execute(
                select(IpRecord.processing_status, func.count(func.distinct(canonical_key))).group_by(IpRecord.processing_status)
            )).all()}

            dept_links = _department_record_links_subquery()
            by_department = {row[0] or "Unknown": row[1] for row in (await session.execute(
                select(Department.name, func.count(func.distinct(dept_links.c.ckey)))
                .select_from(dept_links)
                .join(Department, Department.id == dept_links.c.department_id, isouter=True)
                .group_by(Department.name)
            )).all()}

            by_year = {str(row[0]): row[1] for row in (await session.execute(
                select(func.extract("year", IpRecord.created_at), func.count(func.distinct(canonical_key)))
                .group_by(func.extract("year", IpRecord.created_at))
            )).all()}

            # --- Query 8-9: Cross-table counts ---
            collaborative_rows = (await session.execute(
                select(canonical_key)
                .select_from(IpRecord)
                .join(IpContributor, IpContributor.ip_record_id == IpRecord.id)
                .group_by(canonical_key)
                .having(func.count(IpContributor.id) > 1)
            )).all()

            external_contributions = (await session.execute(
                select(func.count()).select_from(IpContributor).where(IpContributor.is_external.is_(True))
            )).scalar_one()

            # --- Query 10-11: Trend queries (reuse expression object for date_trunc) ---
            upload_bucket = func.date_trunc("month", IpRecord.created_at)
            upload_trend = [TimeSeriesPoint(date=str(row[0]), value=row[1]) for row in (await session.execute(
                select(upload_bucket, func.count(func.distinct(canonical_key))).group_by(upload_bucket).order_by(upload_bucket)
            )).all()]

            verif_bucket = func.date_trunc("month", VerificationAttempt.created_at)
            verification_trend = [TimeSeriesPoint(date=str(row[0]), value=row[1]) for row in (await session.execute(
                select(verif_bucket, func.count()).group_by(verif_bucket).order_by(verif_bucket)
            )).all()]

            return AnalyticsOverview(
                total_faculty=user_row.total_faculty, active_faculty=user_row.active_faculty,
                total_ip_records=ip_row.total_ip_records, verified_records=ip_row.verified_records,
                pending_verification=ip_row.pending_verification, pending_processing=ip_row.pending_processing,
                by_ip_type=by_ip_type, by_verification_status=by_verification_status,
                by_processing_status=by_processing_status, by_department=by_department,
                by_year=by_year, collaborative_records=len(collaborative_rows),
                external_contributions=external_contributions,
                upload_trend=upload_trend, verification_trend=verification_trend,
            )

    async def get_by_faculty(self, faculty_id: str | None = None, page: int = 1, per_page: int = 20) -> tuple[list[FacultyAnalytics], int]:
        async with get_async_session_context() as session:
            query = select(User).where(User.role == "faculty")
            if faculty_id:
                query = query.where(User.faculty_id == faculty_id)
            users = (await session.execute(query.offset((page - 1) * per_page).limit(per_page))).scalars().all()
            total = (await session.execute(select(func.count()).select_from(User).where(User.role == "faculty"))).scalar_one()
            # Single grouped query for all counts instead of N+1 per-user queries
            user_ids = [u.id for u in users]
            counts_map: dict[str, Any] = {}
            if user_ids:
                rows = (await session.execute(
                    select(
                        IpRecord.uploader_id,
                        func.count().label("total"),
                        func.count().filter(IpRecord.verification_status == "VERIFIED").label("verified"),
                        func.count().filter(IpRecord.processing_status.in_(["PENDING", "QUEUED", "PROCESSING"])).label("pending"),
                    )
                    .where(IpRecord.uploader_id.in_(user_ids))
                    .group_by(IpRecord.uploader_id)
                )).all()
                counts_map = {r.uploader_id: r for r in rows}
            results = []
            for user in users:
                c = counts_map.get(user.id)
                results.append(FacultyAnalytics(
                    faculty_id=user.faculty_id or user.id, faculty_name=user.full_name,
                    total_records=c.total if c else 0, verified_records=c.verified if c else 0,
                    pending_records=c.pending if c else 0, by_ip_type={}, by_year={},
                    collaborative_count=0, external_collaborations=0,
                ))
            return results, total

    async def get_by_department(self, department_id: str | None = None, page: int = 1, per_page: int = 20) -> tuple[list[DepartmentAnalytics], int]:
        async with get_async_session_context() as session:
            query = select(Department)
            count_query = select(func.count()).select_from(Department)
            if department_id:
                query = query.where(Department.id == department_id)
                count_query = count_query.where(Department.id == department_id)
            departments = (await session.execute(query.offset((page - 1) * per_page).limit(per_page))).scalars().all()
            total = (await session.execute(count_query)).scalar_one()
            dept_ids = [d.id for d in departments]
            # Single grouped query for IpRecord counts + single grouped query for faculty counts
            ip_counts_map: dict[str, Any] = {}
            fac_counts_map: dict[str, int] = {}
            if dept_ids:
                dept_links = _department_record_links_subquery()
                ip_rows = (await session.execute(
                    select(
                        dept_links.c.department_id,
                        func.count(func.distinct(dept_links.c.ckey)).label("total"),
                        func.count(func.distinct(dept_links.c.ckey)).filter(dept_links.c.ver_status == "VERIFIED").label("verified"),
                    )
                    .where(dept_links.c.department_id.in_(dept_ids))
                    .group_by(dept_links.c.department_id)
                )).all()
                ip_counts_map = {r.department_id: r for r in ip_rows}
                # Authoritative faculty count comes from User.department_id —
                # the old join through IpRecord counted upload rows (inflated
                # when one faculty uploaded many records) and reported zero
                # for departments whose faculty had not uploaded yet.
                fac_rows = (await session.execute(
                    select(User.department_id, func.count().label("cnt"))
                    .where(User.department_id.in_(dept_ids), User.role == "faculty")
                    .group_by(User.department_id)
                )).all()
                fac_counts_map = {r.department_id: r.cnt for r in fac_rows}
            results = []
            for dept in departments:
                c = ip_counts_map.get(dept.id)
                results.append(DepartmentAnalytics(
                    department_id=dept.id, department_name=dept.name,
                    total_faculty=fac_counts_map.get(dept.id, 0),
                    total_records=c.total if c else 0, verified_records=c.verified if c else 0,
                    by_ip_type={}, by_year={},
                ))
            return results, total

    async def get_trends(self, metric: str, granularity: str = "month", date_from: str | None = None, date_to: str | None = None) -> list[TimeSeriesPoint]:
        async with get_async_session_context() as session:
            bucket = func.date_trunc(granularity, IpRecord.created_at)
            rows = await session.execute(select(bucket, func.count()).group_by(bucket).order_by(bucket))
            return [TimeSeriesPoint(date=str(row[0]), value=row[1]) for row in rows.all()]


class ExportService:
    def __init__(self):
        self._jobs: dict[str, dict] = {}

    @staticmethod
    def _render(
        format: ExportFormat,
        records: list[Any],
        selected_fields: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> bytes:
        """Render records strictly as Excel (.xlsx) or PDF."""
        if format is ExportFormat.EXCEL:
            return render_xlsx(records, selected_fields, metadata=metadata)
        if format is ExportFormat.PDF:
            return render_pdf(records, selected_fields, metadata=metadata)
        raise ValueError(f"Unsupported export format: {format}")

    async def create_export(
        self,
        format: ExportFormat,
        filters: dict[str, Any],
        user_id: str,
        user_role: str = "super_admin",
        user_department_id: str | None = None,
    ) -> ExportJob:
        # uuid suffix: the old int(time.time()) id collided when two exports
        # started within the same second and jobs were lost on restart note —
        # uniqueness at least holds within a process lifetime.
        job_id = f"export-{format.value}-{int(time.time())}-{uuid.uuid4().hex[:8]}"
        async with get_async_session_context() as session:
            from datetime import datetime as _dt
            query = select(IpRecord)
            empty_scope = False
            if user_role == "faculty":
                from app.api.faculty import _faculty_record_scope

                query = query.where(_faculty_record_scope(user_id))
            elif user_role == "hod_admin":
                from app.api.hod import _hod_visible_record_ids

                hod_dept = user_department_id or filters.get("department_id") or ""
                visible_ids = await _hod_visible_record_ids(session, str(user_id or ""), str(hod_dept))
                if not visible_ids:
                    empty_scope = True
                else:
                    query = query.where(IpRecord.id.in_(sorted(visible_ids)))
            else:
                if filters.get("faculty_id"):
                    query = query.where(IpRecord.uploader_id == filters["faculty_id"])
                if filters.get("department_id"):
                    query = query.where(_represented_dept_clause(filters["department_id"]))
            if filters.get("ip_type"):
                query = query.where(IpRecord.ip_type == filters["ip_type"])
            if filters.get("verification_status"):
                query = query.where(IpRecord.verification_status == filters["verification_status"])
            if filters.get("processing_status"):
                query = query.where(IpRecord.processing_status == filters["processing_status"])
            if filters.get("workflow_state"):
                query = query.where(IpRecord.workflow_state == filters["workflow_state"])
            if filters.get("is_archived") is not None:
                val = filters["is_archived"]
                flag = val is True or str(val).lower() == "true"
                query = query.where(IpRecord.is_archived.is_(flag))
            if filters.get("date_from"):
                try:
                    query = query.where(IpRecord.created_at >= _dt.fromisoformat(str(filters["date_from"])))
                except ValueError:
                    pass
            if filters.get("date_to"):
                try:
                    query = query.where(IpRecord.created_at <= _dt.fromisoformat(str(filters["date_to"])))
                except ValueError:
                    pass
            if filters.get("search") or filters.get("query"):
                like = f"%{filters.get('search') or filters.get('query')}%"
                query = query.where(or_(IpRecord.title.ilike(like), IpRecord.patent_number.ilike(like), IpRecord.application_number.ilike(like), IpRecord.design_number.ilike(like), IpRecord.applicant.ilike(like)))
            records = [] if empty_scope else (await session.execute(query.order_by(IpRecord.created_at.desc()).limit(5000))).scalars().all()
            export_rows = await self._build_export_rows(session, list(records))
            meta = await self._build_export_metadata(session, filters, user_role=user_role, user_department_id=user_department_id)
            selected_fields = filters.get("selected_fields")
            file_data = self._render(format, export_rows, selected_fields, metadata=meta)
            self._jobs[job_id] = {"id": job_id, "format": format.value, "filters": filters, "status": "completed", "created_at": datetime.now(UTC), "created_by": user_id, "record_count": len(records), "file_data": file_data, "file_path": None, "error": None}
            return ExportJob(id=job_id, format=format, filters=filters, status="completed", created_at=self._jobs[job_id]["created_at"], completed_at=datetime.now(UTC), record_count=len(records))

    @staticmethod
    async def _build_export_rows(session: Any, records: list[IpRecord]) -> list[ExportRecordRow]:
        """Assemble standardized export rows using canonical DB departments only."""
        if not records:
            return []
        rec_ids = [r.id for r in records]
        contribs = (
            await session.execute(
                select(IpContributor)
                .where(IpContributor.ip_record_id.in_(rec_ids))
                .order_by(
                    IpContributor.author_position.asc(),
                    IpContributor.contributor_order.asc(),
                    IpContributor.id.asc(),
                )
            )
        ).scalars().all()

        user_ids: set[str] = {r.uploader_id for r in records if r.uploader_id}
        user_ids.update(c.user_id for c in contribs if c.user_id)
        user_info: dict[str, tuple[str | None, str | None]] = {}
        if user_ids:
            for uid, full_name, dept_name in (
                await session.execute(
                    select(User.id, User.full_name, Department.name)
                    .outerjoin(Department, Department.id == User.department_id)
                    .where(User.id.in_(user_ids))
                )
            ).all():
                user_info[uid] = (full_name, dept_name)

        by_record: dict[str, list[IpContributor]] = {}
        for c in contribs:
            by_record.setdefault(c.ip_record_id, []).append(c)

        out: list[ExportRecordRow] = []
        for idx, rec in enumerate(records, start=1):
            authors: list[str] = []
            seen_authors: set[tuple[str, bool]] = set()
            rec_contribs = by_record.get(rec.id, [])
            for c in rec_contribs:
                is_ext = bool(
                    c.is_external
                    or c.contributor_type == "EXTERNAL"
                    or c.match_status == "CONFIRMED_EXTERNAL"
                )
                if is_ext:
                    disp_name = (c.name or "").strip() or "External Contributor"
                    label = f"{disp_name} (External)"
                elif c.user_id and c.user_id in user_info:
                    u_name, u_dept = user_info[c.user_id]
                    disp_name = (u_name or c.name or "").strip() or "Faculty"
                    label = f"{disp_name} \u2013 {u_dept}" if u_dept else disp_name
                else:
                    disp_name = (c.name or "").strip()
                    label = disp_name
                dedup_key = (" ".join(disp_name.lower().split()), is_ext)
                if label and dedup_key not in seen_authors:
                    seen_authors.add(dedup_key)
                    authors.append(label)

            if not authors:
                if rec.uploader_id and rec.uploader_id in user_info:
                    u_name, u_dept = user_info[rec.uploader_id]
                    if u_name:
                        authors.append(f"{u_name} \u2013 {u_dept}" if u_dept else u_name)
                elif rec.contributor_name:
                    authors.append(rec.contributor_name.strip())

            out.append(
                ExportRecordRow(
                    s_no=idx,
                    title=(rec.title or "").strip() or "Untitled Patent Record",
                    patent_number=(
                        rec.patent_number
                        or rec.design_number
                        or rec.application_number
                        or rec.serial_number
                        or ""
                    ),
                    grant_date=rec.grant_date,
                    authors=authors,
                )
            )
        return out

    @staticmethod
    async def _build_export_metadata(
        session: Any,
        filters: dict[str, Any],
        *,
        user_role: str,
        user_department_id: str | None,
    ) -> dict[str, Any]:
        parts: list[str] = []
        dept_id = user_department_id if user_role == "hod_admin" else filters.get("department_id")
        if dept_id:
            dept_name = (
                await session.execute(select(Department.name).where(Department.id == dept_id))
            ).scalar_one_or_none()
            if dept_name:
                parts.append(f"Department: {dept_name}")
        if filters.get("workflow_state"):
            parts.append(f"State: {filters['workflow_state']}")
        if filters.get("ip_type"):
            parts.append(f"Type: {filters['ip_type']}")
        if filters.get("verification_status"):
            parts.append(f"Verification: {filters['verification_status']}")
        if filters.get("search") or filters.get("query"):
            parts.append(f"Query: {filters.get('search') or filters.get('query')}")
        if not parts:
            parts.append("All Accessible Patent Records" if user_role == "super_admin" else "Authorized Scope")
        return {
            "report_title": "Institutional Patent Export Report",
            "filter_summary": " | ".join(parts),
        }

    async def get_job_status(self, job_id: str) -> dict | None:
        return self._jobs.get(job_id)

    async def get_file(self, job_id: str) -> bytes | None:
        job = self._jobs.get(job_id)
        return job.get("file_data") if job else None


_search_service: SearchService | None = None
_analytics_service: AnalyticsService | None = None
_export_service: ExportService | None = None


def get_search_service() -> SearchService:
    global _search_service
    if _search_service is None:
        _search_service = SearchService()
    return _search_service


def get_analytics_service() -> AnalyticsService:
    global _analytics_service
    if _analytics_service is None:
        _analytics_service = AnalyticsService()
    return _analytics_service


def get_export_service() -> ExportService:
    global _export_service
    if _export_service is None:
        _export_service = ExportService()
    return _export_service


async def search_ip_records(filters: SearchFilters, page: int = 1, per_page: int = 20, sort_by: SearchSortField = SearchSortField.RELEVANCE, sort_order: str = "desc", user_role: str = "faculty", user_id: str | None = None) -> SearchResponse:
    return await get_search_service().search(filters, page, per_page, sort_by, sort_order, user_role, user_id)


async def get_analytics_overview(date_from: str | None = None, date_to: str | None = None) -> AnalyticsOverview:
    return await get_analytics_service().get_overview(date_from, date_to)


async def create_export_job(
    format: ExportFormat,
    filters: dict[str, Any],
    user_id: str,
    user_role: str = "super_admin",
    user_department_id: str | None = None,
) -> ExportJob:
    return await get_export_service().create_export(
        format,
        filters,
        user_id,
        user_role=user_role,
        user_department_id=user_department_id,
    )

