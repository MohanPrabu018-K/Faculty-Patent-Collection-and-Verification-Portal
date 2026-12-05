from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

import structlog

logger = structlog.get_logger()


# ============================================================
# GENERAL TEXT HELPERS
# ============================================================

def _clean_text(value: str | None) -> str:
    """Normalize OCR text while preserving line boundaries."""
    if not value:
        return ""

    value = value.replace("\r\n", "\n").replace("\r", "\n")
    value = value.replace("\u00a0", " ")
    value = re.sub(r"[ \t]+", " ", value)

    return value.strip()


def _clean_inline_text(value: str | None) -> str:
    """Normalize a single-line OCR field."""
    if not value:
        return ""

    value = value.replace("\r\n", " ")
    value = value.replace("\r", " ")
    value = value.replace("\n", " ")
    value = value.replace("\u00a0", " ")

    value = re.sub(r"\s+", " ", value)

    return value.strip(" \t\r\n:;,-")


def _clean_ocr_fragment(value: str | None) -> str:
    """Clean a short OCR fragment."""
    if not value:
        return ""

    value = value.replace("\u00a0", " ")
    value = re.sub(r"\s+", " ", value)

    return value.strip()


# Terminator for single-line OCR fields: a blank line or end of text. Real OCR
# output frequently emits whitespace-only "blank" lines (e.g. "\n \n"), so a
# bare "\n{2,}" misses the terminator and drops the field entirely.
FIELD_BLANK_LINE = r"(?:\n\s*\n|$)"


# ============================================================
# DATE NORMALIZATION
# ============================================================

def normalize_date(raw: Any) -> date | None:
    """Normalize a date string.

    Indian Patent Office documents use DD/MM/YYYY
    for slash-separated dates.
    """

    if not raw:
        return None

    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    if not isinstance(raw, str):
        raw = str(raw)

    raw = _clean_inline_text(raw)
    # Reject explicit IP India / placeholder sentinel dates
    if re.fullmatch(r"0?1[/.\-]0?1[/.\-]1900", raw):
        return None
    # Strip disclaimer asterisks/bullets and spaces around month periods/commas:
    # e.g. "* Aug. 16, 2011", "Oct . 9 , 2018", "18th day of March, 2025"
    cleaned_date = raw.lstrip("*•· ").strip()
    cleaned_date = re.sub(r"\s*,\s*", ", ", cleaned_date)
    cleaned_date = re.sub(r"\s*\.\s*(?=\d|\s|,|$)", ". ", cleaned_date)
    cleaned_date = re.sub(r"\b([A-Za-z]{3,9})\.", r"\1", cleaned_date)
    # Merge single OCR space inside numeric date segments like "05/1 1/2025"
    cleaned_date = re.sub(r"(?<=\d)\s+(?=\d(?:/|-|\.|$))", "", cleaned_date)
    # Map common German patent-office month names (EP / PCT DE covers)
    _de_months = {
        "januar": "January", "februar": "February", "märz": "March", "maerz": "March",
        "april": "April", "mai": "May", "juni": "June", "juli": "July",
        "august": "August", "september": "September", "oktober": "October",
        "november": "November", "dezember": "December",
    }
    for de_m, en_m in _de_months.items():
        cleaned_date = re.sub(rf"\b{de_m}\b", en_m, cleaned_date, flags=re.IGNORECASE)
    # Normalize "Sept" -> "Sep" for Python %b
    cleaned_date = re.sub(r"\bSept\b", "Sep", cleaned_date, flags=re.IGNORECASE)
    # Strip ordinal suffixes: 1st, 2nd, 3rd, 4th, 12th, 22nd, etc.
    cleaned_date = re.sub(r"(?<=\d)(st|nd|rd|th)\b", "", cleaned_date, flags=re.IGNORECASE)
    # Remove phrases like 'day of' or weekday names
    cleaned_date = re.sub(r"\bday\s+of\b", "", cleaned_date, flags=re.IGNORECASE)
    cleaned_date = re.sub(r"\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", "", cleaned_date, flags=re.IGNORECASE)
    cleaned_date = _clean_inline_text(cleaned_date)

    formats = [
        "%Y-%m-%d",
        "%d/%m/%Y",
        "%d-%m-%Y",
        "%d.%m.%Y",
        "%d/%m/%y",
        "%d-%m-%y",
        "%d.%m.%y",
        "%Y/%m/%d",
        "%Y.%m.%d",
        "%B %d, %Y",
        "%b %d, %Y",
        "%B %d %Y",
        "%b %d %Y",
        "%d %B %Y",
        "%d %b %Y",
        "%d. %B %Y",
        "%d. %b %Y",
        "%d %B, %Y",
        "%d %b, %Y",
        "%Y %m %d",
    ]

    for candidate in (cleaned_date, raw):
        for fmt in formats:
            try:
                parsed = datetime.strptime(candidate, fmt).date()
                if 1900 < parsed.year <= 2100 or (parsed.year == 1900 and parsed > date(1900, 1, 1)):
                    return parsed
            except ValueError:
                continue

    # Conservative OCR cleanup.
    cleaned = re.sub(
        r"[^0-9A-Za-z/\-, ]+",
        "",
        cleaned_date,
    ).strip()

    if cleaned not in (cleaned_date, raw):
        for fmt in formats:
            try:
                parsed = datetime.strptime(
                    cleaned,
                    fmt,
                ).date()
                if 1900 < parsed.year <= 2100 or (parsed.year == 1900 and parsed > date(1900, 1, 1)):
                    return parsed
            except ValueError:
                continue

    logger.warning(
        "date_normalization_failed",
        raw=raw,
    )

    return None


def normalize_year(raw: str) -> int | None:
    """Extract a valid year."""
    if not raw:
        return None

    matches = re.findall(
        r"(\d{4})",
        raw,
    )

    if not matches:
        return None

    try:
        year = int(matches[0])

        if 1900 <= year <= 2100:
            return year

    except ValueError:
        pass

    return None


# ============================================================
# IDENTIFIER NORMALIZATION
# ============================================================

def normalize_patent_number(raw: str) -> str | None:
    """Normalize patent number and strip internal USPTO/EPO zero-padding when clear."""
    if not raw:
        return None
    raw_s = raw.strip()
    up_raw = raw_s.upper()
    if "://" in raw_s or up_raw.startswith(("HTTP", "WWW.")) or ".ASPX" in up_raw or "QR" == up_raw:
        return None

    normalized = up_raw
    normalized = re.sub(r"[^A-Z0-9\-]", "", normalized)
    if not re.search(r"\d", normalized) or len(normalized) > 24:
        return None
    # Strip internal leading zeros after US/EP country code (e.g. US010093965B2 -> US10093965B2,
    # EP003123456B1 -> EP3123456B1) while leaving shorter synthetic IDs untouched.
    m = re.match(r"^(US|EP)0+([1-9]\d{5,}[A-Z]\d*)$", normalized)
    if m:
        normalized = f"{m.group(1)}{m.group(2)}"

    if len(normalized) >= 4:
        return normalized

    return None


def _is_publication_only_identifier(ident: str, full_text: str = "") -> bool:
    """True when an identifier is a published application (WO A1/A2, US20xx A1, EP A1/A2, IN A), not a grant."""
    up = (ident or "").strip().upper()
    if re.match(r"^WO\d{4}", up):
        return True
    if re.match(r"^US20\d{2}\d{5,}A\d*$", up):
        return True
    if re.match(r"^(?:EP|IN)\d+A\d*$", up):
        return True
    if "(12) patent application publication" in full_text.lower() and not re.search(r"\(45\)\s*(?:date\s+of\s+patent|date\s+of\s+publication\s+and\s+mention\s+of\s+the\s+grant)", full_text, re.IGNORECASE):
        return True
    return False


def normalize_design_number(raw: str) -> str | None:
    """Normalize design registration number."""
    if not raw:
        return None

    normalized = raw.strip().upper()

    normalized = re.sub(
        r"[^A-Z0-9\-]",
        "",
        normalized,
    )

    if len(normalized) >= 3:
        return normalized

    return None


def normalize_application_number(raw: str) -> str | None:
    """Normalize patent application number."""
    if not raw:
        return None

    normalized = raw.strip().upper()

    normalized = re.sub(
        r"[^A-Z0-9/\-]",
        "",
        normalized,
    )
    if not re.search(r"\d", normalized):
        return None

    if len(normalized) >= 3:
        return normalized

    return None


# ============================================================
# CONTRIBUTOR NORMALIZATION
# ============================================================

def normalize_contributor_name(raw: str) -> str:
    """Normalize contributor name."""
    if not raw:
        return "UNKNOWN"

    name = _clean_inline_text(raw)

    name = re.sub(
        r"[.,;:]+$",
        "",
        name,
    ).strip()

    return name or "UNKNOWN"


def normalize_designation(raw: str) -> str | None:
    """Normalize faculty designation."""
    if not raw:
        return None

    raw = _clean_inline_text(raw)

    designation_map = {
        "assoc. prof.": "Associate Professor",
        "assoc prof.": "Associate Professor",
        "assoc prof": "Associate Professor",
        "associate prof.": "Associate Professor",
        "associate prof": "Associate Professor",
        "associate": "Associate Professor",

        "assistant prof.": "Assistant Professor",
        "assistant prof": "Assistant Professor",
        "asst. prof.": "Assistant Professor",
        "asst prof": "Assistant Professor",
        "assistant": "Assistant Professor",

        "prof.": "Professor",
        "prof": "Professor",
        "professor": "Professor",

        "associate professor": "Associate Professor",
        "assistant professor": "Assistant Professor",

        "lecturer": "Lecturer",
        "senior lecturer": "Senior Lecturer",
        "head": "Head",
    }

    key = raw.lower()

    return designation_map.get(
        key,
        raw,
    )


def normalize_department(raw: str) -> str | None:
    """Normalize department names."""
    if not raw:
        return None

    raw = _clean_inline_text(raw)

    department_map = {
        "computer science":
            "Computer Science",

        "computer science and engineering":
            "Computer Science and Engineering",

        "computer science & engineering":
            "Computer Science & Engineering",

        "cs":
            "Computer Science",

        "cse":
            "Computer Science and Engineering",

        "information science":
            "Information Science",

        "information science and engineering":
            "Information Science and Engineering",

        "information science & engineering":
            "Information Science & Engineering",

        "electrical engineering":
            "Electrical Engineering",

        "mechanical engineering":
            "Mechanical Engineering",

        "artificial intelligence and data science":
            "Artificial Intelligence and Data Science",

        "artificial intelligence & data science":
            "Artificial Intelligence & Data Science",

        "data science":
            "Data Science",
    }

    key = raw.lower()

    return department_map.get(
        key,
        raw,
    )


# ============================================================
# EVIDENCE TRACKING
# ============================================================

class EvidenceTracker:
    """Tracks extraction evidence."""

    def __init__(self):
        self.evidence: dict[
            str,
            list[dict[str, Any]]
        ] = {}

    def add(
        self,
        field: str,
        value: Any,
        source: str,
        confidence: float,
        qr_data: str | None = None,
    ):
        """Add evidence."""

        if field not in self.evidence:
            self.evidence[field] = []

        self.evidence[field].append(
            {
                "value": value,
                "source": source,
                "confidence": confidence,
                "qr_data": qr_data,
            }
        )

    def get(
        self,
        field: str,
    ) -> list[dict[str, Any]] | None:
        return self.evidence.get(field)

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-safe evidence structure."""

        return {
            field: [
                {
                    "value": item["value"],
                    "source": item["source"],
                    "confidence": item["confidence"],
                }
                for item in entries
            ]
            for field, entries in self.evidence.items()
        }


# ============================================================
# MAIN EXTRACTION SERVICE
# ============================================================

class StructuredExtractionService:
    """Deterministic structured extraction service.

    No LLM.
    No external AI API.
    No paid service dependency.
    """

    def __init__(self):
        self.evidence_tracker = EvidenceTracker()

    # ========================================================
    # PUBLIC API
    # ========================================================

    def extract_from_text(
        self,
        text: str,
        ip_type: str,
        qr_data: str | None = None,
    ) -> dict[str, Any]:
        """Extract structured fields from OCR text."""

        self.evidence_tracker = EvidenceTracker()

        text = _clean_text(text)

        result: dict[str, Any] = {
            "ip_type": ip_type,
            "normalized_fields": {},
            "confidence": 0.0,
            "evidence": {},
            "status": "partial",
            "requires_review": False,
            "conflicts": [],
        }

        if not text:
            result["confidence"] = 0.1
            result["requires_review"] = True
            result["status"] = "awaiting_review"

            return result

        if ip_type == "PATENT":
            self._extract_patent_fields(
                text,
                qr_data,
            )

        elif ip_type == "DESIGN_REGISTRATION":
            self._extract_design_fields(
                text,
                qr_data,
            )

        else:
            self._extract_generic_fields(
                text,
            )

        # HOD name for the staged association workflow (items 2-3): extracted
        # for every document type from the same OCR text via the shared
        # helper below. Identity matching happens downstream; here we only
        # capture the labeled name as evidence.
        self._extract_hod_name(text, qr_data)

        result["normalized_fields"] = (
            self.evidence_tracker.to_dict()
        )

        result["evidence"] = (
            result["normalized_fields"]
        )

        result["confidence"] = (
            self._calculate_confidence()
        )

        result["requires_review"] = (
            self._check_review_required(
                ip_type,
                result["confidence"],
            )
        )

        result["status"] = (
            "complete"
            if not result["requires_review"]
            else "awaiting_review"
        )

        return result

    # ========================================================
    # PATENT EXTRACTION
    # ========================================================

    def _extract_patent_fields(
        self,
        text: str,
        qr_data: str | None,
    ):
        """Extract patent fields."""

        # Multi-record Section 43(2) / tabular journal pages list 8+ patents without individual
        # certificate fields; avoid misinterpreting table column headers as a single record.
        is_multi_record_table = bool(
            re.search(r"publication\s+under\s+section\s+43\(2\)\s+in\s+respect\s+of\s+the\s+grant", text, re.IGNORECASE)
        )

        if qr_data and not is_multi_record_table:
            patent_number = normalize_patent_number(qr_data)
            if patent_number:
                if _is_publication_only_identifier(patent_number, text):
                    self.evidence_tracker.add(
                        "publication_number",
                        patent_number,
                        "qr_code",
                        0.9,
                        qr_data,
                    )
                else:
                    self.evidence_tracker.add(
                        "patent_number",
                        patent_number,
                        "qr_code",
                        0.9,
                        qr_data,
                    )

        if (
            "patent_number" not in self.evidence_tracker.evidence
            and not is_multi_record_table
        ):
            patterns = [
                r"\(10\)\s*patent\s*no\.?\s*[:\-]\s*([A-Z]{0,2}\s*[0-9][0-9,\s/\-]*[A-Z]?\d*)",
                r"\(11\)\s*([A-Z]{2}\s*[0-9][0-9\s,\-]*B\d*)",
                r"\(11\)\s*patent\s*(?:no\.?|number)\s*[:\-]?\s*([A-Z0-9][0-9,\s\-]*)",
                r"(?<!\d)11\)\s*\n?\s*([0-9][0-9,]{5,})",
                r"patent\s+no\.?\s*(\d{5,8})\s*\([A-Z0-9/\-]+\)\s*,?\s*dated\s+\d",
                r"patent\s+no\.?\s*[:\-=>]\s*([A-Z0-9][A-Z0-9/\-, ]*?[0-9][A-Z0-9/\-]*)",
                r"patent\s+number\s*[:\-=>]\s*([A-Z0-9][A-Z0-9/\-, ]*?[0-9][A-Z0-9/\-]*)",
                r"no\.?\s*patent\s*[:\-]\s*([A-Z0-9][A-Z0-9/\-]*)",
            ]

            for pattern in patterns:
                match = re.search(
                    pattern,
                    text,
                    re.IGNORECASE,
                )

                if not match:
                    continue

                raw_pat = match.group(1).strip()
                if pattern.startswith(r"(?<!\d)11\)") and "united states patent" in text.lower():
                    raw_pat = f"US{raw_pat}A"
                elif re.fullmatch(r"[0-9,]+", raw_pat) and "patent number" in pattern and "united states patent" in text.lower():
                    raw_pat = f"US{raw_pat}A"

                patent_number = normalize_patent_number(raw_pat)

                if patent_number and not _is_publication_only_identifier(patent_number, text):
                    self.evidence_tracker.add(
                        "patent_number",
                        patent_number,
                        "ocr_text",
                        0.6,
                        qr_data,
                    )
                    break

        # ----------------------------------------------------
        # Application number (patent application publications / journals).
        # ----------------------------------------------------

        if (
            "application_number" not in self.evidence_tracker.evidence
            and not is_multi_record_table
        ):
            app_patterns = [
                r"\(21\)\s*(?:international\s+)?application\s*(?:no\.?|number)\s*[:\-]?\s*([A-Z0-9][0-9A-Z/\-]+)",
                r"\(21\)\s*internationales\s+aktenzeichen\s*[:\-]?\s*([A-Z0-9/\-]+)",
                r"\(21\)\s*anmeldenummer\s*[:\-]?\s*([0-9][0-9.\-]+)",
                r"\(21\)\s*appl\.?\s*no\.?\s*[:\-]?\s*([0-9][0-9/\-,]+)",
                r"(?<!\d)21\s+appl\.?\s*no\.?\s*[:\-]?\s*([0-9][0-9/\-,]+)",
                r"patent\s+no\.?\s*\d{5,8}\s*\(([0-9A-Z/\-]*\d[0-9A-Z/\-]*)\)",
                r"application\s*(?:number|no\.?)\s*[:\-=>]?\s*([A-Z0-9][A-Z0-9/\-]*\d[A-Z0-9/\-]*)",
            ]

            for pattern in app_patterns:
                match = re.search(
                    pattern,
                    text,
                    re.IGNORECASE,
                )

                if not match:
                    continue

                application_number = (
                    normalize_application_number(
                        match.group(1)
                    )
                )

                if application_number:
                    self.evidence_tracker.add(
                        "application_number",
                        application_number,
                        "ocr_text",
                        0.75,
                        qr_data,
                    )
                    break

        # ----------------------------------------------------
        # Title extraction: explicit Title labels first (with DOTALL),
        # then WIPO ST.9 (54) / OCR (64) fallback for US/EP/WO specs.
        # ----------------------------------------------------
        extracted_title = self._extract_patent_title(text, is_multi_record_table=is_multi_record_table)
        if extracted_title:
            self.evidence_tracker.add(
                "title",
                extracted_title[:300],
                "ocr_text",
                0.7,
                qr_data,
            )

        _DATE_TOKEN = (
            r"(\*?\s*\d{1,2}(?:st|nd|rd|th)?[\s/.\-]+(?:[A-Za-zäöüÄÖÜ]+|\d[\s\d]{0,2})[\s/.\-]+(?:\d{4}|\d{2})"
            r"|\*?\s*\d{4}[\s/.\-]+\d{1,2}[\s/.\-]+\d{1,2}"
            r"|\*?\s*\d{1,2}(?:st|nd|rd|th)?\s+(?:day\s+of\s+)?[A-Za-zäöüÄÖÜ]+,?\s+\d{4}"
            r"|\*?\s*[A-Za-z]+\s*\.?\s+\d{1,2}(?:st|nd|rd|th)?\s*,?\s+\d{4})"
        )

        filing_patterns = [
            rf"\(22\)\s*(?:date\s+of\s+filing(?:\s+of\s+application)?|international\s+filing\s+date|internationales\s+anmeldedatum|anmeldetag|filed)\s*[:\-]?\s*(?:\n\s*)?{_DATE_TOKEN}",
            rf"patent\s+no\.?\s*\d{{5,8}}\s*\([A-Z0-9/\-]+\)\s*,?\s*dated\s+{_DATE_TOKEN}\s+granted\s+on",
            rf"(?:\bdate\s+of\s+filing(?:\s+of\s+application)?|filing\s+date|application\s+date|\b22\s+filed)\s*[:\-=>]?\s*(?:\n\s*)?{_DATE_TOKEN}",
            r"(?:\(22\)\s*)?date\s+of\s+filing(?:\s+of\s+application)?\s*[:\-=>]?\s*([^\n]+)",
            r"\bfiling\s+date\s*[:\-=>]?\s*([^\n]+)",
            r"\bapplication\s+date\s*[:\-=>]?\s*([^\n]+)",
        ]

        for pattern in filing_patterns:
            match = re.search(
                pattern,
                text,
                re.IGNORECASE,
            )

            if not match:
                continue

            raw = _clean_inline_text(
                match.group(1)
            )
            # In scanned WIPO/EP docs, a parenthetical numeric date often follows localized date
            paren_date = re.search(r"\((\d{2}[./-]\d{2}[./-]\d{4})\)", raw)
            normalized = normalize_date(paren_date.group(1) if paren_date else raw) or normalize_date(raw)

            if normalized:
                self.evidence_tracker.add(
                    "filing_date",
                    normalized,
                    "ocr_text",
                    0.6,
                    qr_data,
                )
                break

        publication_patterns = [
            rf"(?:\(43\)\s*)?(?:date\s+of\s+publication(?:\s+of\s+application)?|publication\s+date|published\s+date)\s*(?!of\s+patent\s+grant)[:\-]?\s*(?:\n\s*)?{_DATE_TOKEN}",
            r"\(43\)\s*(?:date\s+of\s+publication(?:\s+of\s+application)?|publication\s+date|published\s+date)\s*[:\-]?\s*(?:\n\s*)?([^\n]+)",
            r"date\s+of\s+publication\s+of\s+application\s*[:\-]?\s*([^\n]+)",
            r"(?:publication\s+date|published\s+date)\s*[:\-]?\s*([^\n]+)",
        ]

        for pattern in publication_patterns:
            publication_match = re.search(
                pattern,
                text,
                re.IGNORECASE,
            )

            if not publication_match:
                continue

            raw = _clean_inline_text(
                publication_match.group(1)
            )

            normalized = normalize_date(raw)

            if normalized:
                self.evidence_tracker.add(
                    "published_date",
                    normalized,
                    "ocr_text",
                    0.6,
                    qr_data,
                )
                break

            year = normalize_year(raw)
            if year:
                self.evidence_tracker.add(
                    "published_date",
                    year,
                    "ocr_text",
                    0.3,
                    qr_data,
                )
                break

        grant_patterns = [
            rf"granted\s+on\s+dated\s*[:\-]?\s*{_DATE_TOKEN}",
            rf"(?:\(45\)\s*)?(?:date\s+of\s+(?:grant|publication\s+of\s+patent\s+grant)(?:\s+of\s+[A-Za-z]+)?|grant\s+date|date\s+granted|granted\s+on)\s*[:\-]?\s*(?:\n\s*)?{_DATE_TOKEN}",
            rf"\(45\)\s*date\s+of\s+patent\s*[:\-]?\s*(?:\n\s*)?{_DATE_TOKEN}",
            rf"\(45\)\s*date\s+of\s+publication\s+and\s+mention\s+of\s+the\s+grant\s+of\s+the\s+patent\s*[:\-]?\s*(?:\n\s*)?{_DATE_TOKEN}",
            rf"\(45\)\s*veröffentlichungstag\s+und\s+bekanntmachung\s+des\s+hinweises\s+auf\s+die\s+patenterteilung\s*[:\-]?\s*(?:\n\s*)?{_DATE_TOKEN}",
            rf"\(45\)\s*\n?\s*date\s+of\s+patent\s*[:\-]?\s*\n?\s*{_DATE_TOKEN}",
            rf"(?<!\d)45\)\s*\n?\s*{_DATE_TOKEN}",
            rf"\bgranted\s*[:\-]\s*(?:\n\s*)?{_DATE_TOKEN}",
            r"(?:\(45\)\s*)?(?:date\s+of\s+(?:grant|publication\s+of\s+patent\s+grant)|grant\s+date|date\s+granted|granted\s+on|date\s+of\s+patent)\s*[:\-]?\s*(?:\n\s*)?([^\n]+)",
            rf"\bdated\s+this\s+{_DATE_TOKEN}",
        ]

        # Never fabricate a full date from a bare integer year (or guess when grant_date
        # is missing/ambiguous); leave grant_date empty so manual verification can review.
        for pattern in grant_patterns:
            grant_match = (
                None
                if is_multi_record_table
                else re.search(pattern, text, re.IGNORECASE | re.DOTALL)
            )

            if grant_match:
                raw = _clean_inline_text(
                    grant_match.group(1)
                )

                normalized = normalize_date(raw)

                if normalized:
                    self.evidence_tracker.add(
                        "grant_date",
                        normalized,
                        "ocr_text",
                        0.6,
                        qr_data,
                    )
                    break

        # ----------------------------------------------------
        # Inventors.
        # ----------------------------------------------------

        inventors = (
            []
            if is_multi_record_table
            else self._extract_journal_inventors(text)
        )

        if not inventors and not is_multi_record_table:
            inventors = self._extract_st9_inventors(text, extracted_title=extracted_title)

        if not inventors and not is_multi_record_table:
            inventor_match = re.search(
                r"inventors?\s*[:\-]\s*"
                r"(.+?)" + FIELD_BLANK_LINE,
                text,
                re.IGNORECASE,
            )

            if inventor_match:
                raw = inventor_match.group(1)

                for item in re.split(
                    r",|;|\band\b",
                    raw,
                    flags=re.IGNORECASE,
                ):
                    name = normalize_contributor_name(
                        item
                    )

                    if name != "UNKNOWN":
                        inventors.append(name)

        if inventors:
            self.evidence_tracker.add(
                "inventors",
                inventors,
                "ocr_text",
                0.5,
                qr_data,
            )

            # Mirror inventors as canonical contributors. Downstream stages
            # (faculty identity resolution, association recommendation) consume
            # the canonical `contributors` contract — without this, patent
            # inventors are invisible to identity matching and every patent
            # contributor degrades to EXTERNAL, exactly like design
            # contributors already do via _extract_design_contributors.
            self.evidence_tracker.add(
                "contributors",
                [{"name": name} for name in inventors],
                "ocr_text",
                0.5,
                qr_data,
            )

        # ----------------------------------------------------
        # Applicant.
        #
        # Journal form, e.g.:
        #   (71)Name of Applicant :
        #      1)R P SARATHY INSTITUTE OF TECHNOLOGY
        # Plain form ("Applicant: ...") is kept as fallback.
        # ----------------------------------------------------

        applicant_match = re.search(
            r"(?:\(71\)\s*)?name\s+of\s+applicant"
            r"\s*:?\s*(?:\d+[.)]\s*)?([^\n]+)",
            text,
            re.IGNORECASE,
        )

        if not applicant_match:
            applicant_match = re.search(
                r"(?:applicant|patentee)"
                r"\s*[:\-]\s*(.+?)" + FIELD_BLANK_LINE,
                text,
                re.IGNORECASE,
            )

        if applicant_match:
            applicant = _clean_inline_text(
                applicant_match.group(1)
            )

            if applicant:
                self.evidence_tracker.add(
                    "applicant",
                    applicant[:300],
                    "ocr_text",
                    0.5,
                    qr_data,
                )

    def _extract_patent_title(self, text: str, *, is_multi_record_table: bool = False) -> str | None:
        """Extract patent title from explicit Indian/certificate labels or WIPO ST.9 (54) blocks."""
        if is_multi_record_table:
            return None

        # 0. Indian Rule 74 Patent Certificate granting sentence ("...for an invention entitled <TITLE> as disclosed...")
        cert_match = re.search(
            r"(?:granted\s+to\s+the\s+patentee\s+)?for\s+an\s+invention\s+entitled\s+[\"“']?(.+?)[\"”']?\s+as\s+disclosed\s+in\s+the\s+(?:[^\w\s]{1,3}\s+)*(?:above|aboye)",
            text,
            re.IGNORECASE | re.DOTALL,
        )
        if cert_match:
            cleaned_cert = _clean_inline_text(cert_match.group(1))
            if cleaned_cert and len(cleaned_cert) >= 3:
                return cleaned_cert

        # 1. Explicit INID-tagged "(54)/(64)/(4) Title:" (allows single short continuation word across blank line, stops before IPC/diagrams)
        inid_explicit = re.search(
            r"(?:\(\s*(?:54|64|4)\s*\)|(?<!\d)(?:54|64|4)\))\s*title(?:\s+of\s+the\s+invention)?\s*[:\-]\s*(.+?)"
            r"(?=\n\s*(?:\(\s*\d{2}\s*\)|\(\s*[A-Z]\d\s*\)|[G58]7\)|abstract\s*:)"
            r"|\n\s*\n\s*(?:[:;|]|international|abstract|applicant|inventor|\(\s*10\s*\)|INNA\b|[A-Z]\d{2}[A-Z])"
            r"|\n\s*\n(?![A-Za-z\-]{2,24}\s*(?:\n\s*\n|$))|$)",
            text,
            re.IGNORECASE | re.DOTALL,
        )
        if inid_explicit:
            cleaned = _clean_inline_text(inid_explicit.group(1))
            if cleaned and len(cleaned) >= 3:
                return cleaned

        # 1b. Plain "Title of the invention :" / "Title:" (multiline-safe up to blank line / next tag)
        explicit = re.search(
            r"title(?:\s+of\s+the\s+invention)?\s*[:\-]\s*(.+?)"
            r"(?=\n\s*(?:\(\s*\d{2}\s*\)|\(\s*[A-Z]\d\s*\)|abstract\s*:)|\n\s*\n|$)",
            text,
            re.IGNORECASE | re.DOTALL,
        )
        if explicit:
            raw_t = explicit.group(1)
            cleaned = _clean_inline_text(raw_t)
            if cleaned and len(cleaned) >= 3:
                return cleaned

        # 2. WIPO ST.9 (54) / USPTO OCR "54 ..." / WIPO OCR "(64) Tit..." or "64) Tit..." title blocks
        st9_match = re.search(
            r"(?:\(\s*54\s*\)|(?:^|\n)\s*54\s+|\(?\s*64\s*\)\s*Tit[^\n]*\n)(?:\s*\(?\d{2}\)?\s*\n)*(.+?)"
            r"(?=\n\s*(?:\(\s*(?:51|52|57|58|71|72|73|75|76|84|86|87)\s*\)|71\s+|72\s+|73\s+|75\s+|Int\.?\s*Cl|Assignee|Inventors?)|\n\s*\n|$)",
            text,
            re.IGNORECASE | re.DOTALL,
        )
        if st9_match:
            block = st9_match.group(1)
            # Strip interleaved right-column noise like "(56) References Cited", citations "4,837,049 A ..."
            lines: list[str] = []
            for ln in block.splitlines():
                s = ln.strip()
                if not s:
                    continue
                if re.fullmatch(r"\(?\d{2}\)?", s):
                    continue
                if re.match(r"^(?:\(\s*56\s*\)|References\s+Cited\b|U\.S\.\s+PATENT\s+DOCUMENTS\b|\d[\d,.]+\s+[AB]\d?(?:\s|\*|$)|\d{1,2}/\d{4}\s+[A-Z])", s, re.I):
                    continue
                lines.append(s)

            # On EP B1 documents (54) often has German + English + French translations (e.g.
            # "(54) AN ARRANGEMENT... \n ANORDNUNG... \n AGENCEMENT..." or German first then English)
            # Stop at non-English German/French title translations if identifiable
            filtered: list[str] = []
            for s in lines:
                low = s.lower()
                if re.match(r"^(?:bezeichnung|titel)\s*[:\-]", low):
                    continue
                filtered.append(s)
            if filtered:
                # Heuristic for German/French multi-language (54) blocks on EP B1 PDFs:
                # Re-join wrapped paragraph lines into logical language paragraphs if separated,
                # or stop when a German/French translation header starts.
                en_parts: list[str] = []
                for s in filtered:
                    low = s.lower()
                    if any(tok in low for tok in ("anordnung", "verfahren zur", "système", "procédé", "matériau", "füllstoff", "dispositif", "vorrichtung")):
                        if en_parts:
                            break
                        continue
                    en_parts.append(s)
                candidate = _clean_inline_text(" ".join(en_parts or filtered))
                if candidate and len(candidate) >= 3:
                    return candidate
        return None

    def _extract_st9_inventors(self, text: str, *, extracted_title: str | None = None) -> list[str]:
        """Extract inventors from US/EP/WO ST.9 (72)/(75)/(76) blocks (semicolons/bullets)."""
        boundary = (
            r"(?=\n\s*(?:\(\s*(?:21|22|30|43|45|51|52|56|57|58|60|63|71|73|74|81|84|85|86|87)\s*\)|\(\s*\*\s*\)"
            r"|Assignee\b|Proprietor\b|Patentinhaber\b|Applicant\b|Related\s+U\.S\.|Primary\s+Examiner|Agent\b)|\Z)"
        )
        matched_st9_tag = False
        m = re.search(
            rf"(?:(\(\s*(?:72|75|76)\s*\))\s*)?(?:inventors?|erfinder)\s*[:\-]\s*(.+?){boundary}",
            text,
            re.IGNORECASE | re.DOTALL,
        )
        if m:
            matched_st9_tag = bool(m.group(1))
            region = m.group(2)
        else:
            m = re.search(
                rf"(\(\s*(?:72|75|76)\s*\))\s*(.+?){boundary}",
                text,
                re.IGNORECASE | re.DOTALL,
            )
            if not m:
                return []
            matched_st9_tag = True
            region = m.group(2)

        # Plain comma-separated "Inventor(s): Name1, Name2" without ST.9 tag or
        # semicolon/bullet/country/city cues belongs to the standard fallback splitter.
        has_st9_cues = (
            matched_st9_tag
            or "•" in region
            or ";" in region
            or bool(re.search(r"\(\s*[A-Z]{2}\s*\)", region))
            or bool(re.search(r"\b(?:both|all)\s+of\b", region, re.IGNORECASE))
        )
        if not has_st9_cues:
            return []

        # Clean hyphenated line-wraps (e.g. "PIER-\nPONT") and PyMuPDF/OCR column bleed
        region = re.sub(r"([A-Za-zÀ-ÖØ-öø-ÿ])-\s*\n\s*([A-Za-zÀ-ÖØ-öø-ÿ])", r"\1\2", region)
        title_ref = extracted_title if extracted_title is not None else self._extract_patent_title(text)
        title_upper = re.sub(r"\s+", " ", (title_ref or "").upper()).strip()
        title_words = {w for w in re.findall(r"[A-Za-z0-9]{2,}", title_upper)} if title_upper else set()

        cleaned_lines: list[str] = []
        for raw_line in region.splitlines():
            s = raw_line.strip()
            if not s:
                continue
            if re.match(
                r"^(?:\d[\d,.]+\s*[AB]\d?\b|U\.S\.\s+PATENT|FOREIGN\s+PATENT|OTHER\s+PUB|Primary\s+Examiner"
                r"|\(?\s*64\s*\)\s*Tit|\(\s*10\s*\)\s*International\s+Publication"
                r"|WO\s*\d{4}/|/BLISHED\b|WIPO\b|\[?PCT\b|^\(?\d{2}\)?$)",
                s,
                re.I,
            ):
                continue
            # Exclude 2-column OCR title bleed (pure heading lines matching the extracted patent title)
            # without touching legitimate inventor lines carrying commas or "(CC)" country markers.
            if title_words and "," not in s and not re.search(r"\(\s*[A-Z]{2}\s*\)", s):
                s_upper = re.sub(r"\s+", " ", s.upper()).strip()
                s_words = re.findall(r"[A-Za-z0-9]{2,}", s_upper)
                if len(s_words) >= 2 and s.isupper() and (s_upper in title_upper or all(w in title_words for w in s_words)):
                    continue
            cleaned_lines.append(s)
        joined = " ".join(cleaned_lines)

        # Handle EP bullet list: "• Vogel, Karin 9487 Gamprin (LI) • Neubert, Roland..."
        entries: list[str]
        if "•" in joined:
            entries = [part.strip() for part in joined.split("•") if part.strip()]
        else:
            # Strip trailing "both of Calif." / "all of ..." before semicolon/country-dot split
            joined_clean = re.sub(r",?\s*\b(?:both|all)\s+of\s+[^;.]+", "", joined, flags=re.I)
            # Split on semicolons OR WIPO PCT "(CC)." boundaries between inventors
            entries = [part.strip() for part in re.split(r";|\(\s*[A-Z]{2}\s*\)\s*\.", joined_clean) if part.strip()]

        _NAME_PARTICLES = {"de", "da", "do", "dos", "van", "von", "der", "den", "ten", "ter", "la", "le", "el", "al", "bin", "ibn", "di", "del", "della"}
        _US_STATES = {"AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY", "DC"}

        names: list[str] = []
        seen: set[str] = set()
        for entry in entries:
            # Skip pure street/office address chunks (e.g. "3M Center, ...", "38 Sapir St., 4481000 ...")
            entry_head = entry.split(",")[0].strip()
            if re.match(r"^\s*\d", entry_head) or (
                re.search(r"\b(?:Center|Centre|Post\s+Office|Box|Street|St\.?|Ave|Avenue|Road|Rd\.?|Blvd|Park|Building|University|Institute)\b", entry_head, re.I)
            ):
                continue
            # Skip pure address/postal/country chunks left after OCR line wraps
            e = re.sub(r"\(\s*[A-Z]{2}\s*\)", "", entry)
            # Drop street/postal continuation prefixes like "Minnesota 55133-3427. JENNEN, Jay M."
            m_addr_then_name = re.search(r"\b\d{4,6}(?:-\d{4})?\.?\s+([A-Z][A-Za-z'\-]+,\s+[A-Z][^,;.]+)", e)
            if m_addr_then_name and (e.lstrip()[:1].islower() or re.match(r"^\d", e.strip())):
                e = m_addr_then_name.group(1)
            head = e.split(":")[0].strip()
            parts = [p.strip() for p in head.split(",") if p.strip()]
            if not parts:
                continue
            second_part = re.sub(r"\s+(?:[A-Z]{1,3}-)?\d{3,}.*$", "", parts[1]).strip() if len(parts) >= 2 else ""
            if (
                second_part
                and re.fullmatch(r"[A-Za-zÀ-ÖØ-öø-ÿ.\-'\s]{1,40}", second_part)
                and not re.search(r"\b(?:St|Ave|Rd|Center|Box|Dr|Street|Campus|University|Park|Way|Blvd)\b", second_part, re.I)
                and second_part.strip().upper() not in _US_STATES
            ):
                # Distinguish "LAST, First" (ALL-CAPS surname, EP bullet, or single-word EP surname + capitalized given names)
                is_single_surname = (
                    len(parts[0].split()) == 1
                    and matched_st9_tag
                    and all(w[0].isupper() for w in second_part.split() if w)
                    and len(second_part.split()) >= 2
                )
                if parts[0].isupper() or ("•" in joined and len(parts[0].split()) == 1) or is_single_surname:
                    candidate = f"{second_part} {parts[0].title() if parts[0].isupper() else parts[0]}"
                else:
                    candidate = parts[0]
            else:
                candidate = parts[0]
            # Strip trailing postal numbers / country brackets
            candidate = re.sub(r"\b\d{4,}\b.*$", "", candidate).strip()
            candidate = normalize_contributor_name(candidate)
            toks = candidate.split()
            # Reject obvious OCR-garbled non-name artifacts (e.g. "they SNSSR CA", "foe ond Gre op Ch")
            is_garbled_ocr = (
                not toks
                or (toks[0][0].islower() and toks[0].lower() not in _NAME_PARTICLES)
                or (len(toks) >= 2 and toks[-1] in _US_STATES and len(toks[-2]) >= 4 and toks[-2].isupper() and not re.search(r"[AEIOU]", toks[-2]))
                or sum(1 for t in toks if len(t.rstrip(".")) <= 3 and t.islower()) >= 2
            )
            if not is_garbled_ocr and candidate != "UNKNOWN" and len(candidate) >= 3 and re.search(r"[A-Za-z]{2,}", candidate):
                key = candidate.lower()
                if key not in seen:
                    seen.add(key)
                    names.append(candidate)
        return names

    def _extract_journal_inventors(
        self,
        text: str,
    ) -> list[str]:
        """Extract numbered inventor lists from patent journals.

        Handles clean embedded PDFs as well as scanned 2-column OCR where left-column
        IPC codes/priority fields interleave with numbered inventor entries.
        """

        start_match = re.search(
            r"(?:\(\s*72\s*\)\s*)?name\s+of\s+inventors?(?:\s*\(s\))?\s*(?:\n\s*)?[:=\-]?",
            text,
            re.IGNORECASE,
        )

        if not start_match:
            return []

        rest = text[start_match.end():]

        # Cut at Abstract / Rule 74 certificate granting clause first so interleaved
        # left-column "(31)"/"(32)"/"(51)" lines don't truncate (72)!
        abs_match = re.search(
            r"(?:^|\n)\s*(?:\(\s*57\s*\)|[G5]7\)|\(\s*87\s*\)|\babstract\s*[:\-]|it\s+is\s+hereby\s+certified|çekf\.kr|vkfo\"dk)",
            rest,
            re.IGNORECASE,
        )
        region = rest[: abs_match.start()] if abs_match else rest
        # Keep only English/ASCII portion if bilingual Hindi transliteration block follows on certificates
        if re.search(r"\b1\.\s*[A-Za-z]", region) and "name of inventor" in text.lower():
            # Split inline numbered entries like "1.Badekai Ramachandra Bhat 2.Shreeganesh Subraya Hegde"
            m_hindi = re.search(r"\n[^\n]*(?:ds\s+fy|ds\s+mica|çekf|vuqnÙk)", region)
            if m_hindi:
                region = region[: m_hindi.start()]

        inventors: list[str] = []
        for raw_line in region.splitlines():
            # Support both separate numbered lines ("1)...") and inline Rule 74 numbering ("1.Name1 2.Name2")
            inline_chunks = re.split(r"(?<=\S)\s+(?=\d+[.)]\s*[A-Za-z])", raw_line.strip())
            for chunk in inline_chunks:
                # Keep substring starting from numbered entry "\d+[.)]" even if left-column text precedes it
                m_num = re.search(r"(?:^|\s|\|)(\d+[.)]\s*.+)$", chunk)
                if not m_num:
                    continue
                item = m_num.group(1)
                # Strip chained duplicate numbering like "1) Prof..." or "2)2. Dr..." -> name only
                item = re.sub(r"^\d+[.)]\s*(?:\d+\s*[.)]\s*)?", "", item).strip()
                name = normalize_contributor_name(item)
                if name == "UNKNOWN":
                    continue
                lowered = name.lower()
                if lowered in {"na", "n/a", "nil", "none"} or lowered.startswith("address") or "name of applicant" in lowered:
                    continue
                inventors.append(name)

        unique: list[str] = []
        seen: set[str] = set()

        for name in inventors:
            key = name.strip().lower()

            if key in seen:
                continue

            seen.add(key)
            unique.append(name)

        return unique

    # ========================================================
    # DESIGN EXTRACTION
    # ========================================================

    def _extract_design_fields(
        self,
        text: str,
        qr_data: str | None,
    ):
        """Extract Indian Design Registration fields."""

        text = _clean_text(text)

        document_type = (
            self._detect_design_document_type(
                text
            )
        )

        # ----------------------------------------------------
        # Design number
        # ----------------------------------------------------

        design_number = (
            self._extract_design_number(
                text,
                qr_data,
            )
        )

        if design_number:
            qr_number = (
                normalize_design_number(qr_data)
                if qr_data
                else None
            )

            if qr_number == design_number:
                source = "qr_code"
                confidence = 0.95
            else:
                source = "ocr_text"
                confidence = 0.85

            self.evidence_tracker.add(
                "design_number",
                design_number,
                source,
                confidence,
                qr_data,
            )

        # ----------------------------------------------------
        # Isolate current design record
        # ----------------------------------------------------

        record_text = (
            self._extract_design_record(
                text,
                design_number,
            )
        )

        # ----------------------------------------------------
        # Serial number
        # ----------------------------------------------------

        serial_match = re.search(
            r"serial\s*(?:no\.?|number)?"
            r"\s*[:\-]?\s*"
            r"([0-9A-Z][0-9A-Z/\-]*)",
            text,
            re.IGNORECASE,
        )

        if serial_match:
            serial = _clean_inline_text(
                serial_match.group(1)
            )

            if serial:
                self.evidence_tracker.add(
                    "serial_number",
                    serial,
                    "ocr_text",
                    0.85,
                    qr_data,
                )

        # ----------------------------------------------------
        # Class
        # ----------------------------------------------------

        class_match = re.search(
            r"\bclass\s*[:\-]?\s*"
            r"([0-9]{1,2}\s*-\s*[0-9]{1,2})\b",
            record_text,
            re.IGNORECASE,
        )

        if class_match:
            design_class = re.sub(
                r"\s+",
                "",
                class_match.group(1),
            )

            self.evidence_tracker.add(
                "class",
                design_class,
                "ocr_text",
                0.9,
                qr_data,
            )

        # ----------------------------------------------------
        # Title
        # ----------------------------------------------------

        title = self._extract_design_title(
            record_text
        )

        if title:
            self.evidence_tracker.add(
                "title",
                title[:300],
                "ocr_text",
                0.9,
                qr_data,
            )

        # ----------------------------------------------------
        # Registration date
        #
        # Journal:
        # Date of Registration : 22/10/2024
        #
        # Certificate:
        # Design No. : 435272-001
        # Date       : 22/10/2024
        # ----------------------------------------------------

        if document_type == "CERTIFICATE":
            registration_date = (
                self._extract_certificate_registration_date(
                    text
                )
            )
        else:
            registration_date = (
                self._extract_registration_date(
                    record_text
                )
            )

        if registration_date:
            self.evidence_tracker.add(
                "registration_date",
                registration_date,
                "ocr_text",
                0.9,
                qr_data,
            )

        # ----------------------------------------------------
        # Certificate date
        #
        # ONLY certificate documents.
        # ----------------------------------------------------

        if document_type == "CERTIFICATE":
            certificate_date = (
                self._extract_certificate_date(
                    text,
                    registration_date,
                )
            )

            if certificate_date:
                self.evidence_tracker.add(
                    "certificate_date",
                    certificate_date,
                    "ocr_text",
                    0.9,
                    qr_data,
                )

        # ----------------------------------------------------
        # Priority
        # ----------------------------------------------------

        priority_match = re.search(
            r"\bpriority\b\s*[:\-]?\s*([^\n]+)",
            record_text,
            re.IGNORECASE,
        )

        if priority_match:
            priority = _clean_inline_text(
                priority_match.group(1)
            )

            if priority.upper() not in {
                "",
                "NA",
                "N/A",
                "NIL",
                "NONE",
            }:
                self.evidence_tracker.add(
                    "priority",
                    priority,
                    "ocr_text",
                    0.5,
                    qr_data,
                )

        # ----------------------------------------------------
        # Contributors
        # ----------------------------------------------------

        contributors = (
            self._extract_design_contributors(
                record_text,
                document_text=text,
                document_type=document_type,
            )
        )

        if contributors:
            self.evidence_tracker.add(
                "contributors",
                contributors,
                "ocr_text",
                0.9,
                qr_data,
            )

            inventor_names = [
                item["name"]
                for item in contributors
                if item.get("name")
            ]

            if inventor_names:
                self.evidence_tracker.add(
                    "inventors",
                    inventor_names,
                    "ocr_text",
                    0.9,
                    qr_data,
                )

        # ----------------------------------------------------
        # Applicant
        #
        # Applicant is certificate-specific and must come from an explicit
        # proprietor statement ("in the name of ..."). Joint proprietors
        # are stored as one clean human-readable string. When the document
        # does not name an applicant, nothing is stored: contributor names
        # must never be silently converted into an applicant.
        # ----------------------------------------------------

        if document_type == "CERTIFICATE":
            applicant_names = (
                self._extract_certificate_applicants(
                    text
                )
            )

            if applicant_names:
                self.evidence_tracker.add(
                    "applicant",
                    ", ".join(applicant_names),
                    "ocr_text",
                    0.85,
                    qr_data,
                )

    # ========================================================
    # DESIGN DOCUMENT TYPE
    # ========================================================

    def _detect_design_document_type(
        self,
        text: str,
    ) -> str:
        """Detect journal vs design certificate."""

        lower = text.lower()

        certificate_score = 0
        journal_score = 0

        certificate_markers = [
            "original",
            "certified that",
            "in the name of",
            "serial no",
            "design no.",
            "design no",
            "registered",
            "certificate",
        ]

        journal_markers = [
            "the patent office journal",
            "patent office journal",
            "priority",
            "date of registration",
        ]

        for marker in certificate_markers:
            if marker in lower:
                certificate_score += 1

        for marker in journal_markers:
            if marker in lower:
                journal_score += 1

        if re.search(
            r"\bin\s+the\s+name\s+of\b",
            text,
            re.IGNORECASE,
        ):
            certificate_score += 3

        if re.search(
            r"\bcertified\s+that\b",
            text,
            re.IGNORECASE,
        ):
            certificate_score += 3

        if (
            "patent office journal" in lower
            or "the patent office journal" in lower
        ):
            journal_score += 5

        if journal_score > certificate_score:
            return "JOURNAL"

        if certificate_score > 0:
            return "CERTIFICATE"

        return "UNKNOWN"

    # ========================================================
    # DESIGN NUMBER
    # ========================================================

    def _extract_design_number(
        self,
        text: str,
        qr_data: str | None,
    ) -> str | None:
        """Extract Indian design registration number."""

        if qr_data:
            qr_number = normalize_design_number(
                qr_data
            )

            if (
                qr_number
                and re.search(
                    r"\d{3,}-\d{3,}",
                    qr_number,
                )
            ):
                return qr_number

        patterns = [
            r"design\s*(?:number|no\.?)"
            r"\s*[:\-]?\s*"
            r"([0-9A-Z][0-9A-Z\-/]*)",

            r"fMtkbu\s+la[-]?\s*/?"
            r"\s*design\s+no\.?"
            r"\s*[:\-]?\s*"
            r"([0-9A-Z][0-9A-Z\-/]*)",
        ]

        for pattern in patterns:
            match = re.search(
                pattern,
                text,
                re.IGNORECASE,
            )

            if not match:
                continue

            number = normalize_design_number(
                match.group(1)
            )

            if number:
                return number

        candidates = re.findall(
            r"\b\d{5,7}-\d{3}\b",
            text,
        )

        if candidates:
            return normalize_design_number(
                candidates[0]
            )

        return None

    # ========================================================
    # DESIGN RECORD ISOLATION
    # ========================================================

    def _extract_design_record(
        self,
        text: str,
        design_number: str | None,
    ) -> str:
        """Isolate one design record from journal."""

        if not design_number:
            return text

        matches = list(
            re.finditer(
                re.escape(design_number),
                text,
                re.IGNORECASE,
            )
        )

        if not matches:
            return text

        first = matches[0]

        start = first.start()

        remaining = text[
            first.end():
        ]

        next_design = re.search(
            r"\b\d{5,7}-\d{3}\b",
            remaining,
        )

        if next_design:
            end = (
                first.end()
                + next_design.start()
            )
        else:
            end = len(text)

        record = text[
            start:end
        ]

        if len(record) > 15000:
            record = record[:15000]

        return _clean_text(record)

    # ========================================================
    # DESIGN TITLE
    # ========================================================

    def _extract_design_title(
        self,
        record_text: str,
    ) -> str | None:
        """Extract design title."""

        patterns = [
            r"\btitle\s*[:\-]\s*"
            r"(.+?)"
            r"(?=\n\s*(?:priority|design\s+number|"
            r"date\s+of\s+registration|serial|class)\b|$)",

            r"\btitle\s+"
            r"(.+?)"
            r"(?=\n\s*(?:priority|design\s+number|"
            r"date\s+of\s+registration|serial|class)\b|$)",

            # Certificate wording:
            # application of such design to TITLE in the name
            r"application\s+of\s+such\s+design\s+to\s+"
            r"(.+?)"
            r"\s+in\s+the\s+name\s+of\b",
        ]

        for pattern in patterns:
            match = re.search(
                pattern,
                record_text,
                re.IGNORECASE | re.DOTALL,
            )

            if not match:
                continue

            title = _clean_inline_text(
                match.group(1)
            )

            if title:
                return title

        return None

    # ========================================================
    # JOURNAL REGISTRATION DATE
    # ========================================================

    def _extract_registration_date(
        self,
        record_text: str,
    ) -> date | None:
        """Extract journal registration date."""

        patterns = [
            r"date\s+of\s+registration"
            r"\s*[:\-]?\s*"
            r"([0-9]{1,2}/[0-9]{1,2}/[0-9]{2,4})",

            r"registration\s+date"
            r"\s*[:\-]?\s*"
            r"([0-9]{1,2}/[0-9]{1,2}/[0-9]{2,4})",

            r"date\s+of\s+registration"
            r"\s*[:\-]?\s*"
            r"([0-9]{1,2}-[0-9]{1,2}-[0-9]{2,4})",

            r"registration\s+date"
            r"\s*[:\-]?\s*"
            r"([0-9]{1,2}-[0-9]{1,2}-[0-9]{2,4})",
        ]

        for pattern in patterns:
            match = re.search(
                pattern,
                record_text,
                re.IGNORECASE,
            )

            if not match:
                continue

            normalized = normalize_date(
                match.group(1)
            )

            if normalized:
                return normalized

        return None

    # ========================================================
    # CERTIFICATE REGISTRATION DATE
    # ========================================================

    def _extract_certificate_registration_date(
        self,
        document_text: str,
    ) -> date | None:
        """Extract registration date from certificate.

        Typical certificate structure:

        Design No. : 435272-001
        Date       : 22/10/2024

        This date is the design registration date.
        """

        # ----------------------------------------------------
        # Primary deterministic pattern.
        # ----------------------------------------------------

        pattern = (
            r"design\s*(?:number|no\.?)"
            r"\s*[:\-]?\s*"
            r"[0-9A-Z][0-9A-Z\-/]*"
            r".{0,150}?"
            r"\b(?:date\s+of\s+registration|registration\s+date|date)\b"
            r"\s*[:\-]?\s*"
            r"([0-9]{1,2}/[0-9]{1,2}/[0-9]{2,4})"
        )

        match = re.search(
            pattern,
            document_text,
            re.IGNORECASE | re.DOTALL,
        )

        if match:
            normalized = normalize_date(
                match.group(1)
            )

            if normalized:
                return normalized

        # ----------------------------------------------------
        # Hyphen date fallback.
        # ----------------------------------------------------

        pattern_hyphen = (
            r"design\s*(?:number|no\.?)"
            r"\s*[:\-]?\s*"
            r"[0-9A-Z][0-9A-Z\-/]*"
            r".{0,150}?"
            r"\b(?:date\s+of\s+registration|registration\s+date|date)\b"
            r"\s*[:\-]?\s*"
            r"([0-9]{1,2}-[0-9]{1,2}-[0-9]{2,4})"
        )

        match = re.search(
            pattern_hyphen,
            document_text,
            re.IGNORECASE | re.DOTALL,
        )

        if match:
            normalized = normalize_date(
                match.group(1)
            )

            if normalized:
                return normalized

        # Explicit registration date label fallback
        pattern_explicit = (
            r"\b(?:date\s+of\s+registration|registration\s+date)\b"
            r"\s*[:\-]?\s*"
            r"([0-9]{1,2}[/\-][0-9]{1,2}[/\-][0-9]{2,4})"
        )
        match = re.search(pattern_explicit, document_text, re.IGNORECASE)
        if match:
            normalized = normalize_date(match.group(1))
            if normalized:
                return normalized

        return None

    # ========================================================
    # CERTIFICATE DATE
    # ========================================================

    def _extract_certificate_date(
        self,
        document_text: str,
        registration_date: date | None,
    ) -> date | None:
        """Extract certificate issue date.

        The certificate issue date is normally the final
        date printed on the certificate.

        Registration date is explicitly excluded.
        """

        # ----------------------------------------------------
        # Explicit certificate date labels.
        # ----------------------------------------------------

        explicit_patterns = [
            r"(?:certificate\s+date|"
            r"date\s+of\s+certificate)"
            r"\s*[:\-]?\s*"
            r"([0-9]{1,2}/[0-9]{1,2}/[0-9]{2,4})",

            r"(?:certificate\s+date|"
            r"date\s+of\s+certificate)"
            r"\s*[:\-]?\s*"
            r"([0-9]{1,2}-[0-9]{1,2}-[0-9]{2,4})",
        ]

        for pattern in explicit_patterns:
            for match in re.finditer(
                pattern,
                document_text,
                re.IGNORECASE,
            ):
                normalized = normalize_date(
                    match.group(1)
                )

                if not normalized:
                    continue

                if (
                    registration_date is None
                    or normalized != registration_date
                ):
                    return normalized

        # ----------------------------------------------------
        # Collect all dates.
        # ----------------------------------------------------

        date_matches = list(
            re.finditer(
                r"\b"
                r"(?:"
                r"[0-9]{1,2}/[0-9]{1,2}/[0-9]{2,4}"
                r"|"
                r"[0-9]{1,2}-[0-9]{1,2}/[0-9]{2,4}"
                r"|"
                r"[0-9]{1,2}-[0-9]{1,2}-[0-9]{2,4}"
                r")"
                r"\b",
                document_text,
            )
        )

        # ----------------------------------------------------
        # Last date excluding registration date.
        # ----------------------------------------------------

        for match in reversed(date_matches):
            normalized = normalize_date(
                match.group(0)
            )

            if not normalized:
                continue

            if (
                registration_date is not None
                and normalized == registration_date
            ):
                continue

            return normalized

        return None

    # ========================================================
    # CONTRIBUTOR REGION
    # ========================================================

    def _extract_contributor_region(
        self,
        record_text: str,
        document_type: str,
    ) -> str:
        """Extract contributor region."""

        if document_type == "CERTIFICATE":
            match = re.search(
                r"\bin\s+the\s+name\s+of\b",
                record_text,
                re.IGNORECASE,
            )

            if match:
                return record_text[
                    match.end():
                ]

            return record_text

        # ----------------------------------------------------
        # Journal:
        #
        # Class
        # 1.Dr...
        # 2.Dr...
        # Date of Registration
        # ----------------------------------------------------

        class_match = re.search(
            r"\bclass\s*[:\-]?\s*"
            r"[0-9]{1,2}\s*-\s*[0-9]{1,2}\b",
            record_text,
            re.IGNORECASE,
        )

        start = (
            class_match.end()
            if class_match
            else 0
        )

        end = len(record_text)

        end_matches = []

        for pattern in [
            r"\bdate\s+of\s+registration\b",
            r"\bregistration\s+date\b",
        ]:
            match = re.search(
                pattern,
                record_text[start:],
                re.IGNORECASE,
            )

            if match:
                end_matches.append(
                    start + match.start()
                )

        if end_matches:
            end = min(end_matches)

        return _clean_text(
            record_text[start:end]
        )

    # ========================================================
    # CERTIFICATE PROSE STOPPER
    # ========================================================

    def _stop_at_certificate_prose(
        self,
        block: str,
    ) -> str:
        """Stop before certificate legal boilerplate."""

        if not block:
            return ""

        block = block.replace(
            "\r\n",
            "\n",
        ).replace(
            "\r",
            "\n",
        )

        block = block.replace(
            "\u00a0",
            " ",
        )

        block = re.sub(
            r"[ \t]+",
            " ",
            block,
        )

        english_patterns = [
            r"\bCertified\s+that\b",
            r"\bCertified\b",
            r"\bthe\s+design\s+of\s+which\b",
            r"\bIn\s+pursuance\s+of\b",
            r"\bDesigns\s+Act\b",
            r"\bDesigns\s+Rules\b",
            r"\bDate\s+of\s+Registration\b",
            r"\bregistration\s+as\s+of\b",
        ]

        hindi_patterns = [
            r"\bfMtkbu\s+vf/kfu;e\b",
            r"\bfMtkbu\s+fu;e\b",
            r"\bvf/kfu;e\]\s*2000\b",
            r"\bfu;e\]\s*2001\b",
            r"\bds\s+v/;/khu\b",
            r"\bçko/kkuksa\s+ds\s+vuqlj.k\s+esaA\b",
        ]

        positions: list[int] = []

        for pattern in (
            english_patterns
            + hindi_patterns
        ):
            match = re.search(
                pattern,
                block,
                re.IGNORECASE,
            )

            if match:
                positions.append(
                    match.start()
                )

        if positions:
            block = block[
                :min(positions)
            ]

        block = re.sub(
            r"\s*,?\s*et\s+al\.?\s*$",
            "",
            block,
            flags=re.IGNORECASE,
        )

        block = re.sub(
            r"\s+",
            " ",
            block,
        )

        block = block.strip(
            " \t\r\n:;,-"
        )

        block = re.sub(
            r"\.(?=\s*$)",
            "",
            block,
        ).strip()

        return block

    # ========================================================
    # CONTRIBUTOR BLOCK
    # ========================================================

    def _clean_contributor_block(
        self,
        block: str,
    ) -> str:
        """Clean contributor block."""

        if not block:
            return ""

        block = self._stop_at_certificate_prose(
            block
        )

        block = _clean_inline_text(
            block
        )

        block = re.sub(
            r"\.(?=\s*$)",
            "",
            block,
        ).strip()

        return block

    # ========================================================
    # CONTRIBUTOR PARSER
    # ========================================================

    def _parse_contributor_block(
        self,
        block: str,
        number: int,
    ) -> dict[str, Any] | None:
        """Parse one contributor."""

        if not block:
            return None

        block = self._clean_contributor_block(
            block
        )

        if not block:
            return None

        block = re.sub(
            rf"^\s*{number}\s*\.\s*",
            "",
            block,
        ).strip()

        if not block:
            return None

        # ----------------------------------------------------
        # Designation boundary.
        #
        # IMPORTANT:
        # "Associate" / "Assistant" must NOT become part
        # of the contributor name.
        # ----------------------------------------------------

        designation_boundary = re.search(
            r"\s+"
            r"(?:"
            r"Associate\s+Professor"
            r"|Assistant\s+Professor"
            r"|Professor\s*&\s*Head"
            r"|Professor"
            r"|Senior\s+Lecturer"
            r"|Lecturer"
            r"|Head"
            r")"
            r"(?:\s|,|$)",
            block,
            re.IGNORECASE,
        )

        if not designation_boundary:
            # Fallback: try matching Associate/Assistant as standalone words
            designation_boundary = re.search(
                r"\s+"
                r"(?:"
                r"\bAssociate\b"
                r"|\bAssistant\b"
                r")"
                r"(?:\s|,|$)",
                block,
                re.IGNORECASE,
            )

        if designation_boundary:
            name_part = block[
                :designation_boundary.start()
            ].strip()

            remainder = block[
                designation_boundary.end():
            ].strip()

            designation_raw = (
                designation_boundary.group(0).strip()
            )

            designation_raw = re.sub(
                r"^[,\s]+",
                "",
                designation_raw,
            )

            if re.search(
                r"Professor\s*&\s*Head",
                designation_raw,
                re.IGNORECASE,
            ):
                designation_raw = (
                    "Professor & Head"
                )

            elif re.search(
                r"Associate\s+Professor",
                designation_raw,
                re.IGNORECASE,
            ):
                designation_raw = (
                    "Associate Professor"
                )

            elif re.search(
                r"Assistant\s+Professor",
                designation_raw,
                re.IGNORECASE,
            ):
                designation_raw = (
                    "Assistant Professor"
                )

            elif re.search(
                r"\bProfessor\b",
                designation_raw,
                re.IGNORECASE,
            ):
                designation_raw = "Professor"

            elif re.search(
                r"\bAssociate\b",
                designation_raw,
                re.IGNORECASE,
            ):
                designation_raw = (
                    "Associate Professor"
                )

            elif re.search(
                r"\bAssistant\b",
                designation_raw,
                re.IGNORECASE,
            ):
                designation_raw = (
                    "Assistant Professor"
                )

        else:
            # No designation found - try to extract name by finding department/institution boundary
            name_part = block
            remainder = ""
            designation_raw = ""

            # Search for department pattern to split name from department
            dept_match = re.search(
                r"\s+(?:Department\s+of|Dept\.?\s+of)\s+",
                block,
                re.IGNORECASE,
            )
            if dept_match:
                name_part = block[:dept_match.start()].strip()
                remainder = block[dept_match.start():].strip()
            else:
                # Try institution pattern
                inst_match = re.search(
                    r"\s+[A-Z][a-z]+(?:\s+[A-Z][a-z]+)*,\s*[A-Za-z]",
                    block
                )
                if inst_match:
                    # This is a heuristic - look for ", City" pattern
                    pass

        if not name_part:
            return None

        # If no designation found, still try to extract department/institution from full block
        search_text = remainder if remainder else block

        name = normalize_contributor_name(
            name_part
        )

        if name == "UNKNOWN":
            return None

        contributor: dict[str, Any] = {
            "number": number,
            "name": name,
        }

        # ----------------------------------------------------
        # Designation
        # ----------------------------------------------------

        if designation_raw:
            designation = normalize_designation(
                designation_raw
            )

            if designation:
                contributor[
                    "designation"
                ] = designation

        # ----------------------------------------------------
        # Department
        #
        # IMPORTANT FIX:
        #
        # Department of Information Science and Engineering
        # -> Information Science and Engineering
        #
        # Department of CSE, FET, MRIIRS
        # -> CSE
        # -> Computer Science and Engineering
        # ----------------------------------------------------

        department_match = re.search(
            r"(?:Department\s+of|Dept\.?\s+of)\s+"
            r"(?P<department>[^,\n]+)",
            search_text,
            re.IGNORECASE,
        )

        department = None

        if department_match:
            department = _clean_inline_text(
                department_match.group(
                    "department"
                )
            )

        if department:
            contributor[
                "department"
            ] = normalize_department(
                department
            )

        # ----------------------------------------------------
        # Institution + location + state + PIN
        # ----------------------------------------------------

        institution_match = re.search(
            r"(?:Department\s+of|Dept\.?\s+of)"
            r"\s+.+?,\s*"
            r"(?P<institution>.+?)"
            r",\s*"
            r"(?P<location>[A-Za-z .'-]+)"
            r",\s*"
            r"(?P<state>"
            r"Karnataka|Tamil Nadu|Haryana|Kerala|"
            r"Maharashtra|Delhi|Andhra Pradesh|"
            r"Telangana|Rajasthan|Gujarat|"
            r"West Bengal|Uttar Pradesh|"
            r"Madhya Pradesh"
            r")"
            r"(?:,\s*(?:Pin|PIN)\s*:?\s*"
            r"(?P<pin>\d{6}))?",
            search_text,
            re.IGNORECASE,
        )

        if institution_match:
            institution = _clean_inline_text(
                institution_match.group(
                    "institution"
                )
            )

            if institution:
                contributor[
                    "institution"
                ] = institution

            location = _clean_inline_text(
                institution_match.group(
                    "location"
                )
            )

            if location:
                contributor[
                    "location"
                ] = location

            state = _clean_inline_text(
                institution_match.group(
                    "state"
                )
            )

            if state:
                contributor[
                    "state"
                ] = state

            pin = institution_match.group(
                "pin"
            )

            if pin:
                contributor[
                    "pin_code"
                ] = pin

        # ----------------------------------------------------
        # PIN fallback
        # ----------------------------------------------------

        if "pin_code" not in contributor:
            pin_match = re.search(
                r"\b(?:Pin|PIN)\s*:\s*"
                r"(\d{6})\b",
                search_text,
                re.IGNORECASE,
            )

            if pin_match:
                contributor[
                    "pin_code"
                ] = pin_match.group(1)

        # ----------------------------------------------------
        # State fallback
        # ----------------------------------------------------

        if "state" not in contributor:
            state_match = re.search(
                r"\b("
                r"Karnataka|Tamil Nadu|Haryana|Kerala|"
                r"Maharashtra|Delhi|Andhra Pradesh|"
                r"Telangana|Rajasthan|Gujarat|"
                r"West Bengal|Uttar Pradesh|"
                r"Madhya Pradesh"
                r")\b",
                search_text,
                re.IGNORECASE,
            )

            if state_match:
                contributor[
                    "state"
                ] = state_match.group(1)

        return contributor

    # ========================================================
    # DESIGN CONTRIBUTORS
    # ========================================================

    def _extract_design_contributors(
        self,
        record_text: str,
        document_text: str | None = None,
        document_type: str = "UNKNOWN",
    ) -> list[dict[str, Any]]:
        """Extract numbered contributors."""

        region = self._extract_contributor_region(
            record_text,
            document_type,
        )

        if not region:
            return []

        matches = list(
            re.finditer(
                r"(?<![\d-])"
                r"(?P<number>"
                r"10|[1-9]"
                r")"
                r"\s*\.\s*"
                r"(?="
                r"(?:Dr\.?|Prof\.?|Mr\.?|Mrs\.?|Ms\.?)"
                r"\s+"
                r")",
                region,
                re.IGNORECASE,
            )
        )

        if not matches:
            return []

        contributors: list[
            dict[str, Any]
        ] = []

        for index, match in enumerate(matches):
            number = int(
                match.group("number")
            )

            start = match.end()

            if index + 1 < len(matches):
                end = matches[
                    index + 1
                ].start()
            else:
                end = len(region)

            block = region[
                start:end
            ]

            block = self._stop_at_certificate_prose(
                block
            )

            contributor = (
                self._parse_contributor_block(
                    block,
                    number,
                )
            )

            if contributor:
                contributors.append(
                    contributor
                )

        # ----------------------------------------------------
        # Deduplicate contributors by name.
        # ----------------------------------------------------

        unique: list[
            dict[str, Any]
        ] = []

        seen: set[str] = set()

        for contributor in contributors:
            key = contributor[
                "name"
            ].strip().lower()

            if key in seen:
                continue

            seen.add(key)
            unique.append(
                contributor
            )

        return unique

    # ========================================================
    # CERTIFICATE APPLICANTS
    # ========================================================

    def _extract_certificate_applicants(
        self,
        text: str,
    ) -> list[str]:
        """Extract all certificate applicant names."""

        match = re.search(
            r"\bin\s+the\s+name\s+of\b"
            r"(?P<names>.+?)"
            r"(?="
            r"\bfMtkbu\s+vf/kfu;e\b"
            r"|"
            r"\bCertified\b"
            r"|"
            r"\bIn\s+pursuance\b"
            r"|"
            r"\n\s*\n"
            r"|$)",
            text,
            re.IGNORECASE | re.DOTALL,
        )

        if not match:
            return []

        region = match.group(
            "names"
        )

        region = self._stop_at_certificate_prose(
            region
        )

        matches = list(
            re.finditer(
                r"(?<![\d-])"
                r"(?P<number>"
                r"10|[1-9]"
                r")"
                r"\s*\.\s*",
                region,
            )
        )

        names: list[str] = []

        if matches:
            for index, item in enumerate(matches):
                start = item.end()

                if index + 1 < len(matches):
                    end = matches[
                        index + 1
                    ].start()
                else:
                    end = len(region)

                raw_name = region[
                    start:end
                ]

                raw_name = (
                    self._stop_at_certificate_prose(
                        raw_name
                    )
                )

                raw_name = _clean_inline_text(
                    raw_name
                )

                # Remove designation/legal continuation.
                raw_name = re.split(
                    r"\b(?:Professor|"
                    r"Associate Professor|"
                    r"Assistant Professor|"
                    r"Department)\b",
                    raw_name,
                    maxsplit=1,
                    flags=re.IGNORECASE,
                )[0]

                name = normalize_contributor_name(
                    raw_name
                )

                if name != "UNKNOWN":
                    names.append(name)

            return names

        # ----------------------------------------------------
        # Fallback
        # ----------------------------------------------------

        chunks = re.split(
            r"(?=(?:Dr\.?|Prof\.?)\s+)",
            region,
            flags=re.IGNORECASE,
        )

        for chunk in chunks:
            name = normalize_contributor_name(
                chunk
            )

            if (
                name != "UNKNOWN"
                and len(name) < 150
            ):
                names.append(name)

        return names

    # ========================================================
    # GENERIC EXTRACTION
    # ========================================================

    def _extract_generic_fields(
        self,
        text: str,
    ):
        """Extract generic identifier candidates."""

        identifiers = re.findall(
            r"\b[A-Z0-9]{4,}"
            r"(?:[-/][A-Z0-9]{2,})*\b",
            text,
        )

        if not identifiers:
            return

        unique = list(
            dict.fromkeys(
                identifiers
            )
        )

        self.evidence_tracker.add(
            "identifier_candidates",
            unique[:10],
            "ocr_text",
            0.3,
        )

    # ========================================================
    # HOD NAME (staged association workflow)
    # ========================================================

    def _extract_hod_name(
        self,
        text: str,
        qr_data: str | None = None,
    ) -> str | None:
        """Extract a labeled HOD (Head of Department) name.

        Conservative patterns only: an explicit HOD/Head-of-Department label
        followed by a separator. Department names captured by accident (e.g.
        "Head of Department : Computer Science") are skipped via keyword
        guard; anything else is left to the identity-matching threshold
        downstream, so no request can be misdirected by this step alone.
        """
        patterns = [
            r"\bhod\s+(?:name\s*)?[:\-]\s*([^\n]+)",
            r"\bhead\s+of\s+(?:the\s+)?department\s*[:\-]\s*([^\n]+)",
        ]
        for pattern in patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if not match:
                continue
            raw = _clean_inline_text(match.group(1))
            if not raw:
                continue
            lowered = raw.lower()
            # Never treat a department/organization name as a person: skip
            # known organization keywords outright…
            if any(
                kw in lowered
                for kw in (
                    "department",
                    "college",
                    "university",
                    "institute",
                    "school",
                )
            ):
                continue
            # …and require a person indicator (title or initial). A bare
            # "Head of Department : Computer Science" must not become HOD
            # evidence; the identity threshold downstream is the second gate,
            # but evidence should already be person-shaped. Missing titles
            # simply yield no evidence (manual fallback preserved).
            if not re.search(r"\b(dr|mr|mrs|ms|miss|prof)\.?\b", lowered) and not re.search(
                r"\b[A-Z]\.", raw
            ):
                continue
            name = normalize_contributor_name(raw)
            if name and name != "UNKNOWN":
                self.evidence_tracker.add(
                    "hod_name",
                    name,
                    "ocr_text",
                    0.5,
                    qr_data,
                )
                return name
        return None

    # ========================================================
    # CONFIDENCE
    # ========================================================

    def _calculate_confidence(
        self,
    ) -> float:
        """Calculate weighted extraction confidence."""

        evidence = (
            self.evidence_tracker.evidence
        )

        if not evidence:
            return 0.1

        total_weight = 0.0
        weighted_sum = 0.0

        for entries in evidence.values():
            for entry in entries:
                confidence = float(
                    entry.get(
                        "confidence",
                        0.0,
                    )
                )

                source = str(
                    entry.get(
                        "source",
                        "",
                    )
                ).lower()

                if "qr" in source:
                    weight = 3.0
                elif "ocr" in source:
                    weight = 2.0
                else:
                    weight = 1.0

                total_weight += weight
                weighted_sum += (
                    confidence * weight
                )

        if total_weight == 0:
            return 0.1

        return round(
            min(
                weighted_sum / total_weight,
                1.0,
            ),
            2,
        )

    # ========================================================
    # REVIEW DECISION
    # ========================================================

    def _check_review_required(
        self,
        ip_type: str,
        confidence: float,
    ) -> bool:
        """Determine whether human review is required."""

        if confidence < 0.5:
            return True

        if (
            ip_type == "PATENT"
            and confidence < 0.7
        ):
            return True

        if (
            ip_type == "DESIGN_REGISTRATION"
            and confidence < 0.6
        ):
            return True

        evidence = (
            self.evidence_tracker.evidence
        )

        has_core_id = (
            "patent_number" in evidence
            or "design_number" in evidence
        )

        if (
            has_core_id
            and confidence >= 0.5
        ):
            return False

        return True


# ============================================================
# DEFAULT SERVICE INSTANCE
# ============================================================

extraction_service = (
    StructuredExtractionService()
)