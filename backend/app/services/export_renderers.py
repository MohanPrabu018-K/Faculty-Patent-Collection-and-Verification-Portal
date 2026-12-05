"""Standardized institutional export renderers (PDF & Excel .xlsx ONLY) + date helpers.

Standardized business export contract:
  - Supported formats ONLY: ``pdf`` and ``excel`` (.xlsx)
  - Canonical business columns:
      1. S.No
      2. Patent Title
      3. Patent Number
      4. Grant Date
      5. Authors Name & Department

Excel (.xlsx) builds a valid OOXML package with ``xl/styles.xml``, bold navy header,
frozen top row, auto-filter, numeric Excel date cells (``dd-mm-yyyy``), wrapped text,
calculated column widths, and dynamic row heights (no merged data cells).

PDF builds an institutional multi-page A4 Landscape report via PyMuPDF (``fitz``)
with report header & metadata, repeating styled table headers on every page, exact
word-wrapped cell layout, clean alternating rows, empty-state handling, and ``Page X of Y``
footers on every page.
"""
from __future__ import annotations

import datetime as dt
import io
import math
import re
import zipfile
from dataclasses import dataclass, field
from typing import Any, Iterable
from xml.sax.saxutils import escape as xml_escape

import fitz

# ---------------------------------------------------------------------------
# Canonical Business Export Column Schema
# ---------------------------------------------------------------------------

STANDARD_EXPORT_COLUMNS: list[tuple[str, str]] = [
    ("s_no", "S.No"),
    ("title", "Patent Title"),
    ("patent_number", "Patent Number"),
    ("grant_date", "Grant Date"),
    ("authors", "Authors Name & Department"),
]

# Legacy/alias mapping so selected_fields containing canonical business aliases
# still maps deterministically without ever exposing internal DB columns.
_COLUMN_ALIASES: dict[str, str] = {
    "s_no": "s_no",
    "sno": "s_no",
    "serial": "s_no",
    "title": "title",
    "patent_title": "title",
    "patent_number": "patent_number",
    "design_number": "patent_number",
    "application_number": "patent_number",
    "grant_date": "grant_date",
    "authors": "authors",
    "authors_department": "authors",
    "faculty_name": "authors",
    "department": "authors",
}


def resolve_export_columns(selected_fields: list[str] | None = None) -> list[tuple[str, str]]:
    """Resolve active business columns for export rendering.

    Non-business / internal technical fields are ignored. If filtering leaves
    zero business columns, all standard business columns are returned.
    """
    if not selected_fields:
        return list(STANDARD_EXPORT_COLUMNS)
    wanted: set[str] = set()
    for raw in selected_fields:
        mapped = _COLUMN_ALIASES.get(str(raw).strip().lower())
        if mapped:
            wanted.add(mapped)
    resolved = [(k, lbl) for k, lbl in STANDARD_EXPORT_COLUMNS if k in wanted]
    return resolved or list(STANDARD_EXPORT_COLUMNS)


# ---------------------------------------------------------------------------
# Date Formatting & Record Normalization Helpers
# ---------------------------------------------------------------------------

def _local_calendar_date(value: dt.datetime) -> dt.date:
    """Convert timezone-aware timestamps from TIMESTAMPTZ columns to IST calendar dates."""
    if value.tzinfo is not None:
        try:
            from zoneinfo import ZoneInfo

            value = value.astimezone(ZoneInfo("Asia/Kolkata"))
        except Exception:
            pass
    return value.date()


def api_date_only(value: Any) -> str | None:
    """Serialize a calendar date or datetime for JSON API responses (YYYY-MM-DD)."""
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return _local_calendar_date(value).isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    s = str(value).strip()
    if not s or s.lower() in {"none", "null"}:
        return None
    return s.split("T", 1)[0].split(" ", 1)[0]


def coerce_export_date(value: Any) -> dt.date | None:
    """Coerce a date, datetime, or ISO/DMY string into a Python ``datetime.date``."""
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return _local_calendar_date(value)
    if isinstance(value, dt.date):
        return value
    text = str(value).strip()
    if not text or text.lower() in {"none", "null"}:
        return None
    # Strip trailing time component if ISO timestamp
    head = text.split("T", 1)[0].split(" ", 1)[0]
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            parsed = dt.datetime.strptime(head, fmt).date()
            if 1900 <= parsed.year <= 2100:
                return parsed
        except ValueError:
            continue
    return None


def format_display_date(value: Any, empty: str = "\u2014") -> str:
    """Format a date cleanly as DD-MM-YYYY for institutional PDF display."""
    d = coerce_export_date(value)
    return d.strftime("%d-%m-%Y") if d else empty


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    s = re.sub(r"[ \t\r\f\v]+", " ", str(value).replace("\u00a0", " "))
    s = re.sub(r" *\n *", "\n", s)
    return s.strip()


@dataclass
class ExportRecordRow:
    """Normalized record payload passed to PDF and Excel renderers."""

    s_no: int = 1
    title: str = ""
    patent_number: str = ""
    grant_date: dt.date | None = None
    authors: list[str] = field(default_factory=list)

    @property
    def authors_text(self) -> str:
        return "\n".join(a for a in self.authors if a.strip())


def normalize_export_rows(records: Iterable[Any]) -> list[ExportRecordRow]:
    """Normalize heterogeneous input items (ExportRecordRow, dict, ORM object) identically."""
    rows: list[ExportRecordRow] = []
    for idx, rec in enumerate(records, start=1):
        if isinstance(rec, ExportRecordRow):
            rows.append(
                ExportRecordRow(
                    s_no=idx,
                    title=_clean_text(rec.title) or "Untitled Patent Record",
                    patent_number=_clean_text(rec.patent_number),
                    grant_date=coerce_export_date(rec.grant_date),
                    authors=[_clean_text(a) for a in rec.authors if _clean_text(a)],
                )
            )
            continue

        getter = rec.get if isinstance(rec, dict) else lambda k, d=None: getattr(rec, k, d)
        title = _clean_text(getter("title") or getter("patent_title")) or "Untitled Patent Record"
        patent_number = _clean_text(
            getter("patent_number")
            or getter("design_number")
            or getter("application_number")
            or getter("serial_number")
        )
        grant_date = coerce_export_date(getter("grant_date"))

        raw_authors = getter("authors") or getter("authors_list")
        authors: list[str] = []
        if isinstance(raw_authors, list):
            authors = [_clean_text(a) for a in raw_authors if _clean_text(a)]
        elif isinstance(raw_authors, str) and raw_authors.strip():
            authors = [_clean_text(part) for part in raw_authors.splitlines() if _clean_text(part)]
        else:
            fallback_name = _clean_text(getter("faculty_name") or getter("contributor_name"))
            fallback_dept = _clean_text(getter("department"))
            if fallback_name and fallback_dept:
                authors = [f"{fallback_name} \u2013 {fallback_dept}"]
            elif fallback_name:
                authors = [fallback_name]

        rows.append(
            ExportRecordRow(
                s_no=idx,
                title=title,
                patent_number=patent_number,
                grant_date=grant_date,
                authors=authors,
            )
        )
    return rows


# ---------------------------------------------------------------------------
# Excel (.xlsx) OOXML Renderer
# ---------------------------------------------------------------------------

def _excel_col_name(idx_zero: int) -> str:
    name = ""
    n = idx_zero
    while True:
        name = chr(ord("A") + (n % 26)) + name
        n = n // 26 - 1
        if n < 0:
            break
    return name


def _excel_serial_date(d: dt.date) -> int:
    """Convert Python date to Excel 1900-based serial number (post-1900 exact)."""
    return (d - dt.date(1899, 12, 30)).days


def _estimate_wrapped_lines(text: str, col_width: int) -> int:
    if not text:
        return 1
    usable = max(8, col_width - 3)
    total = 0
    for paragraph in text.split("\n"):
        if not paragraph:
            total += 1
            continue
        words = paragraph.split(" ")
        line_len = 0
        lines = 1
        for word in words:
            wlen = len(word)
            if line_len == 0:
                if wlen > usable:
                    lines += (wlen - 1) // usable
                    line_len = wlen % usable or usable
                else:
                    line_len = wlen
            elif line_len + 1 + wlen <= usable:
                line_len += 1 + wlen
            else:
                lines += 1
                if wlen > usable:
                    lines += (wlen - 1) // usable
                    line_len = wlen % usable or usable
                else:
                    line_len = wlen
        total += lines
    return max(1, total)


def _xlsx_styles_xml() -> str:
    """Minimal, fully valid OOXML styles.xml supporting headers, dates, and text wrapping."""
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<numFmts count="1">'
        '<numFmt numFmtId="164" formatCode="dd-mm-yyyy"/>'
        "</numFmts>"
        '<fonts count="2">'
        '<font><sz val="10.5"/><color rgb="FF0F172A"/><name val="Calibri"/></font>'
        '<font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>'
        "</fonts>"
        '<fills count="4">'
        '<fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="gray125"/></fill>'
        '<fill><patternFill patternType="solid"><fgColor rgb="FF1E3A8A"/><bgColor indexed="64"/></patternFill></fill>'
        '<fill><patternFill patternType="solid"><fgColor rgb="FFF8FAFC"/><bgColor indexed="64"/></patternFill></fill>'
        "</fills>"
        '<borders count="2">'
        "<border><left/><right/><top/><bottom/><diagonal/></border>"
        '<border>'
        '<left style="thin"><color rgb="FFCBD5E1"/></left>'
        '<right style="thin"><color rgb="FFCBD5E1"/></right>'
        '<top style="thin"><color rgb="FFCBD5E1"/></top>'
        '<bottom style="thin"><color rgb="FFCBD5E1"/></bottom>'
        "<diagonal/>"
        "</border>"
        "</borders>"
        '<cellStyleXfs count="1">'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="0"/>'
        "</cellStyleXfs>"
        '<cellXfs count="6">'
        # 0: Default body
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="1" applyFont="1" applyBorder="1" applyAlignment="1">'
        '<alignment horizontal="left" vertical="top" wrapText="1"/>'
        "</xf>"
        # 1: Header (navy fill, bold white text)
        '<xf numFmtId="0" fontId="1" fillId="2" borderId="1" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">'
        '<alignment horizontal="center" vertical="center" wrapText="1"/>'
        "</xf>"
        # 2: S.No centered
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="1" applyFont="1" applyBorder="1" applyAlignment="1">'
        '<alignment horizontal="center" vertical="top" wrapText="1"/>'
        "</xf>"
        # 3: Real Excel Date dd-mm-yyyy
        '<xf numFmtId="164" fontId="0" fillId="0" borderId="1" applyNumberFormat="1" applyFont="1" applyBorder="1" applyAlignment="1">'
        '<alignment horizontal="center" vertical="top"/>'
        "</xf>"
        # 4: Odd zebra left-aligned wrapped
        '<xf numFmtId="0" fontId="0" fillId="3" borderId="1" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">'
        '<alignment horizontal="left" vertical="top" wrapText="1"/>'
        "</xf>"
        # 5: Odd zebra centered (S.No / blank date)
        '<xf numFmtId="0" fontId="0" fillId="3" borderId="1" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">'
        '<alignment horizontal="center" vertical="top" wrapText="1"/>'
        "</xf>"
        # Wait: add style index 6 for odd zebra Date if count matches; let's adjust count=7 cleanly:
        '</cellXfs></styleSheet>'
    ).replace(
        '<cellXfs count="6">', '<cellXfs count="7">'
    ).replace(
        "</cellXfs>",
        '<xf numFmtId="164" fontId="0" fillId="3" borderId="1" applyNumberFormat="1" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">'
        '<alignment horizontal="center" vertical="top"/>'
        "</xf></cellXfs>",
    )


def render_xlsx(
    records: Iterable[Any],
    selected_fields: list[str] | None = None,
    *,
    metadata: dict[str, Any] | None = None,
) -> bytes:
    """Render an institutional, repair-free OOXML Excel workbook (``.xlsx``)."""
    columns = resolve_export_columns(selected_fields)
    rows = normalize_export_rows(records)
    col_keys = [k for k, _ in columns]
    col_labels = [lbl for _, lbl in columns]

    # Compute sensible column widths from content
    min_max_width = {
        "s_no": (8, 10),
        "title": (32, 58),
        "patent_number": (18, 28),
        "grant_date": (15, 16),
        "authors": (32, 56),
    }
    col_widths: dict[str, int] = {}
    for key, label in columns:
        lo, hi = min_max_width[key]
        longest = len(label) + 3
        for row in rows:
            if key == "s_no":
                val = str(row.s_no)
            elif key == "title":
                val = row.title
            elif key == "patent_number":
                val = row.patent_number
            elif key == "grant_date":
                val = "DD-MM-YYYY"
            else:
                val = row.authors_text
            for line in val.splitlines() or [""]:
                longest = max(longest, len(line) + 3)
        col_widths[key] = max(lo, min(hi, longest))

    cols_xml = "".join(
        f'<col min="{i + 1}" max="{i + 1}" width="{col_widths[key]}" customWidth="1"/>'
        for i, key in enumerate(col_keys)
    )

    row_xml_parts: list[str] = []

    # Row 1: Styled Table Header
    header_cells = "".join(
        f'<c r="{_excel_col_name(c)}1" t="inlineStr" s="1"><is><t>{xml_escape(lbl)}</t></is></c>'
        for c, lbl in enumerate(col_labels)
    )
    row_xml_parts.append(f'<row r="1" ht="26" customHeight="1">{header_cells}</row>')

    # Data rows
    for row_idx, rec in enumerate(rows, start=2):
        is_odd_band = (row_idx % 2) == 1
        max_lines = 1
        cells: list[str] = []

        for c_idx, key in enumerate(col_keys):
            ref = f"{_excel_col_name(c_idx)}{row_idx}"
            if key == "s_no":
                style = 5 if is_odd_band else 2
                cells.append(f'<c r="{ref}" s="{style}"><v>{rec.s_no}</v></c>')
            elif key == "grant_date":
                if rec.grant_date is not None:
                    style = 6 if is_odd_band else 3
                    cells.append(f'<c r="{ref}" s="{style}"><v>{_excel_serial_date(rec.grant_date)}</v></c>')
                else:
                    style = 5 if is_odd_band else 2
                    cells.append(f'<c r="{ref}" t="inlineStr" s="{style}"><is><t></t></is></c>')
            else:
                text_val = (
                    rec.title
                    if key == "title"
                    else rec.patent_number
                    if key == "patent_number"
                    else rec.authors_text
                )
                max_lines = max(max_lines, _estimate_wrapped_lines(text_val, col_widths[key]))
                style = 4 if is_odd_band else 0
                preserve = ' xml:space="preserve"' if ("\n" in text_val or text_val.startswith(" ") or text_val.endswith(" ")) else ""
                cells.append(
                    f'<c r="{ref}" t="inlineStr" s="{style}"><is><t{preserve}>{xml_escape(text_val)}</t></is></c>'
                )

        row_height = max(21, min(400, max_lines * 15 + 6))
        row_xml_parts.append(f'<row r="{row_idx}" ht="{row_height}" customHeight="1">{"".join(cells)}</row>')

    last_col = _excel_col_name(len(columns) - 1)
    last_row = max(1, len(rows) + 1)
    auto_filter_xml = f'<autoFilter ref="A1:{last_col}{last_row}"/>'

    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetViews>"
        '<sheetView workbookViewId="0">'
        '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
        "</sheetView>"
        "</sheetViews>"
        '<sheetFormatPr defaultRowHeight="20"/>'
        f"<cols>{cols_xml}</cols>"
        f'<sheetData>{"".join(row_xml_parts)}</sheetData>'
        f"{auto_filter_xml}"
        "</worksheet>"
    )

    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        "</Types>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        "<sheets>"
        '<sheet name="Patents Report" sheetId="1" r:id="rId1"/>'
        "</sheets>"
        "</workbook>"
    )
    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        "</Relationships>"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        zf.writestr("xl/styles.xml", _xlsx_styles_xml())
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Institutional Multi-Page PDF Renderer (PyMuPDF / fitz)
# ---------------------------------------------------------------------------

_PDF_FONT_REG = fitz.Font("helv")
_PDF_FONT_BOLD = fitz.Font("hebo")

_UNICODE_SAFE_MAP = str.maketrans({
    "\u2013": "-",
    "\u2014": "-",
    "\u2018": "'",
    "\u2019": "'",
    "\u201c": '"',
    "\u201d": '"',
    "\u2022": "-",
    "\u2212": "-",
    "\u00b0": " deg",
    "\u00b5": "u",
    "\u03bc": "u",
    "\u2264": "<=",
    "\u2265": ">=",
})


def _pdf_safe_text(text: str, font: fitz.Font = _PDF_FONT_REG) -> str:
    """Keep text renderable by Base14 Helvetica without missing-glyph tofu boxes."""
    if not text:
        return ""
    text = text.translate(_UNICODE_SAFE_MAP)
    out_chars: list[str] = []
    for ch in text:
        if ch == "\n":
            out_chars.append(ch)
        elif ord(ch) < 32:
            continue
        elif font.has_glyph(ord(ch)):
            out_chars.append(ch)
        else:
            out_chars.append(" ")
    return "".join(out_chars)


def _wrap_pdf_lines(
    text: str,
    max_width: float,
    font: fitz.Font,
    fontsize: float,
) -> list[str]:
    """Deterministically wrap text to fit inside ``max_width`` points."""
    cleaned = _pdf_safe_text(text, font)
    if not cleaned.strip():
        return [""]

    wrapped: list[str] = []
    for paragraph in cleaned.split("\n"):
        p = paragraph.strip()
        if not p:
            wrapped.append("")
            continue
        words = p.split(" ")
        current = ""
        for word in words:
            candidate = word if not current else f"{current} {word}"
            if font.text_length(candidate, fontsize=fontsize) <= max_width:
                current = candidate
                continue
            if current:
                wrapped.append(current)
                current = ""
            # Word itself is wider than max_width -> split by characters cleanly
            if font.text_length(word, fontsize=fontsize) <= max_width:
                current = word
            else:
                chunk = ""
                for ch in word:
                    if font.text_length(chunk + ch, fontsize=fontsize) <= max_width:
                        chunk += ch
                    else:
                        if chunk:
                            wrapped.append(chunk)
                        chunk = ch
                current = chunk
        if current:
            wrapped.append(current)
    return wrapped or [""]


def _col_widths_for_pdf(columns: list[tuple[str, str]], usable_width: float) -> dict[str, float]:
    base_weights = {
        "s_no": 40.0,
        "title": 244.0,
        "patent_number": 110.0,
        "grant_date": 82.0,
        "authors": 298.0,
    }
    raw_sum = sum(base_weights[k] for k, _ in columns)
    scale = usable_width / raw_sum
    widths = {k: round(base_weights[k] * scale, 2) for k, _ in columns}
    # Adjust rounding drift onto last column
    last_k = columns[-1][0]
    widths[last_k] = round(usable_width - sum(v for k, v in widths.items() if k != last_k), 2)
    return widths


def render_pdf(
    records: Iterable[Any],
    selected_fields: list[str] | None = None,
    *,
    metadata: dict[str, Any] | None = None,
) -> bytes:
    """Render a multi-page institutional A4 Landscape PDF patent report."""
    columns = resolve_export_columns(selected_fields)
    rows = normalize_export_rows(records)
    meta = metadata or {}

    page_w, page_h = 842.0, 595.0  # A4 Landscape
    margin_x = 34.0
    margin_top = 30.0
    margin_bottom = 36.0
    usable_w = page_w - 2 * margin_x
    footer_y = page_h - 20.0
    content_bottom = page_h - margin_bottom

    col_widths = _col_widths_for_pdf(columns, usable_w)

    # Colors
    navy = (0.118, 0.227, 0.541)       # #1E3A8A
    dark_navy = (0.059, 0.161, 0.290)  # #0F294A
    slate = (0.200, 0.255, 0.333)      # #334155
    muted = (0.392, 0.455, 0.545)      # #64748B
    border_col = (0.796, 0.835, 0.882) # #CBD5E1
    zebra_bg = (0.973, 0.980, 0.988)   # #F8FAFC
    white = (1.0, 1.0, 1.0)
    black_ink = (0.059, 0.090, 0.165)  # #0F172A

    generated_at = meta.get("generated_at") or dt.datetime.now(dt.UTC).strftime("%d-%m-%Y %H:%M UTC")
    filter_summary = _clean_text(meta.get("filter_summary") or "")
    report_title = _clean_text(meta.get("report_title") or "Institutional Patent Export Report")
    portal_name = "Faculty Patent Collection & Verification Portal"

    doc = fitz.open()

    def _draw_page_chrome(page: fitz.Page, is_first_page: bool) -> float:
        # Top accent stripe
        page.draw_rect(fitz.Rect(margin_x, margin_top, page_w - margin_x, margin_top + 4), color=None, fill=navy)
        y = margin_top + 10.0

        if is_first_page:
            page.insert_text(
                (margin_x, y + 12),
                _pdf_safe_text(portal_name, _PDF_FONT_BOLD),
                fontname="hebo",
                fontsize=14.0,
                color=dark_navy,
            )
            y += 18.0
            page.insert_text(
                (margin_x, y + 10),
                _pdf_safe_text(report_title, _PDF_FONT_REG),
                fontname="helv",
                fontsize=10.5,
                color=slate,
            )
            # Metadata bar on right / below subtitle
            meta_line = f"Generated: {generated_at}   |   Total Records: {len(rows)}"
            if filter_summary:
                meta_line += f"   |   Scope: {filter_summary}"
            meta_lines = _wrap_pdf_lines(meta_line, usable_w, _PDF_FONT_REG, 8.5)
            y += 16.0
            for ml in meta_lines:
                page.insert_text(
                    (margin_x, y + 8),
                    ml,
                    fontname="helv",
                    fontsize=8.5,
                    color=muted,
                )
                y += 11.5
            y += 4.0
        else:
            page.insert_text(
                (margin_x, y + 9),
                _pdf_safe_text(f"{portal_name} \u2014 {report_title}", _PDF_FONT_BOLD),
                fontname="hebo",
                fontsize=9.5,
                color=dark_navy,
            )
            page.draw_line(
                fitz.Point(margin_x, y + 14),
                fitz.Point(page_w - margin_x, y + 14),
                color=border_col,
                width=0.6,
            )
            y += 20.0

        return y

    def _draw_table_header(page: fitz.Page, y: float) -> float:
        header_h = 24.0
        x = margin_x
        for key, label in columns:
            w = col_widths[key]
            rect = fitz.Rect(x, y, x + w, y + header_h)
            page.draw_rect(rect, color=navy, fill=navy, width=0.5)
            fs = 9.0
            lbl = _pdf_safe_text(label, _PDF_FONT_BOLD)
            txt_w = _PDF_FONT_BOLD.text_length(lbl, fontsize=fs)
            if key in {"s_no", "grant_date"}:
                tx = x + max(4.0, (w - txt_w) / 2.0)
            else:
                tx = x + 6.0
            page.insert_text((tx, y + 15.5), lbl, fontname="hebo", fontsize=fs, color=white)
            x += w
        return y + header_h

    def _new_page(is_first: bool) -> tuple[fitz.Page, float]:
        p = doc.new_page(width=page_w, height=page_h)
        y_after_header = _draw_page_chrome(p, is_first)
        y_after_thead = _draw_table_header(p, y_after_header)
        return p, y_after_thead

    page, cur_y = _new_page(is_first=True)

    if not rows:
        empty_h = 46.0
        rect = fitz.Rect(margin_x, cur_y, page_w - margin_x, cur_y + empty_h)
        page.draw_rect(rect, color=border_col, fill=zebra_bg, width=0.6)
        msg = "No patent records match the selected export criteria."
        mw = _PDF_FONT_REG.text_length(msg, fontsize=10.0)
        page.insert_text(
            (margin_x + (usable_w - mw) / 2.0, cur_y + 27.0),
            msg,
            fontname="helv",
            fontsize=10.0,
            color=slate,
        )
    else:
        cell_fs = 8.8
        line_h = 11.8
        pad_x = 6.0
        pad_y = 6.0

        for row_idx, rec in enumerate(rows):
            # Prepare wrapped lines for every column
            wrapped_cells: dict[str, list[str]] = {}
            max_lines = 1
            for key, _ in columns:
                w = col_widths[key]
                if key == "s_no":
                    lines = [str(rec.s_no)]
                elif key == "title":
                    lines = _wrap_pdf_lines(rec.title, w - 2 * pad_x, _PDF_FONT_REG, cell_fs)
                elif key == "patent_number":
                    val = rec.patent_number or "\u2014"
                    lines = _wrap_pdf_lines(val, w - 2 * pad_x, _PDF_FONT_REG, cell_fs)
                elif key == "grant_date":
                    lines = [format_display_date(rec.grant_date, empty="-")]
                else:
                    val = rec.authors_text or "\u2014"
                    lines = _wrap_pdf_lines(val, w - 2 * pad_x, _PDF_FONT_REG, cell_fs)
                wrapped_cells[key] = lines
                max_lines = max(max_lines, len(lines))

            row_h = max(22.0, max_lines * line_h + 2 * pad_y)
            # If row exceeds remaining page height, start a fresh page with repeating header
            max_body_h = content_bottom - cur_y
            if row_h > max_body_h:
                # Cap absurdly tall single row cleanly only if even a blank page can't hold it
                page, cur_y = _new_page(is_first=False)
                avail_on_fresh = content_bottom - cur_y
                if row_h > avail_on_fresh:
                    max_fit_lines = max(1, int((avail_on_fresh - 2 * pad_y) // line_h))
                    for k in wrapped_cells:
                        if len(wrapped_cells[k]) > max_fit_lines:
                            wrapped_cells[k] = wrapped_cells[k][: max_fit_lines - 1] + ["..."]
                    row_h = max_fit_lines * line_h + 2 * pad_y

            fill_col = zebra_bg if (row_idx % 2 == 1) else white
            x = margin_x
            for key, _ in columns:
                w = col_widths[key]
                rect = fitz.Rect(x, cur_y, x + w, cur_y + row_h)
                page.draw_rect(rect, color=border_col, fill=fill_col, width=0.5)
                lines = wrapped_cells[key]
                ty = cur_y + pad_y + 8.5
                for line in lines:
                    if key in {"s_no", "grant_date"}:
                        lw = _PDF_FONT_REG.text_length(line, fontsize=cell_fs)
                        tx = x + max(3.0, (w - lw) / 2.0)
                    else:
                        tx = x + pad_x
                    page.insert_text((tx, ty), line, fontname="helv", fontsize=cell_fs, color=black_ink)
                    ty += line_h
                x += w

            cur_y += row_h

    # Second pass: deterministic footer ("Page X of Y") on every page
    # Re-index doc[page_idx] rather than keeping Page wrappers across doc.new_page() calls.
    total_pages = doc.page_count
    for page_idx in range(total_pages):
        p = doc[page_idx]
        page_num = page_idx + 1
        p.draw_line(
            fitz.Point(margin_x, footer_y - 10),
            fitz.Point(page_w - margin_x, footer_y - 10),
            color=border_col,
            width=0.5,
        )
        p.insert_text(
            (margin_x, footer_y),
            _pdf_safe_text("Faculty Patent Collection & Verification Portal \u2014 Official Report", _PDF_FONT_REG),
            fontname="helv",
            fontsize=8.0,
            color=muted,
        )
        page_label = f"Page {page_num} of {total_pages}"
        plw = _PDF_FONT_REG.text_length(page_label, fontsize=8.0)
        p.insert_text(
            (page_w - margin_x - plw, footer_y),
            page_label,
            fontname="helv",
            fontsize=8.0,
            color=slate,
        )

    pdf_bytes = doc.tobytes(garbage=3, deflate=True)
    doc.close()
    return pdf_bytes
