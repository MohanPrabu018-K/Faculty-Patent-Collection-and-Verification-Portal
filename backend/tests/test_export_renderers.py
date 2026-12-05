"""Unit tests for standardized PDF & Excel-only export renderers + extension map."""
from __future__ import annotations

import datetime as dt
import io
import xml.etree.ElementTree as ET
import zipfile

import fitz

from app.api.search_analytics_exports import _EXPORT_FILENAME_EXT
from app.services import export_renderers as renderers


class _FakeRecord:
    def __init__(self, **kwargs):
        self.id = kwargs.get("id", "rec-1")
        self.ip_type = kwargs.get("ip_type", "PATENT")
        self.patent_number = kwargs.get("patent_number", "512345")
        self.design_number = kwargs.get("design_number", "")
        self.application_number = kwargs.get("application_number", "")
        self.title = kwargs.get("title", "Adaptive Smart Grid Controller")
        self.grant_date = kwargs.get("grant_date", dt.datetime(2024, 10, 22, 0, 0, 0))
        self.certificate_date = kwargs.get("certificate_date", dt.datetime(2024, 5, 3, 0, 0, 0))
        self.authors = kwargs.get("authors", ["Dr. Arun Kumar \u2013 CSE", "John Doe (External)"])


def test_only_pdf_and_excel_renderers_and_extensions_supported():
    assert set(_EXPORT_FILENAME_EXT.keys()) == {"excel", "pdf"}
    assert _EXPORT_FILENAME_EXT["excel"] == "xlsx"
    assert _EXPORT_FILENAME_EXT["pdf"] == "pdf"
    for removed in ("render_csv", "render_json", "render_docx", "render_txt"):
        assert not hasattr(renderers, removed)


def test_xlsx_has_canonical_headers_freeze_pane_autofilter_and_real_date():
    out = renderers.render_xlsx([_FakeRecord()])
    assert out[:2] == b"PK"
    with zipfile.ZipFile(io.BytesIO(out)) as zf:
        names = set(zf.namelist())
        assert {"[Content_Types].xml", "xl/workbook.xml", "xl/styles.xml", "xl/worksheets/sheet1.xml"}.issubset(names)
        sheet_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
        wb_xml = zf.read("xl/workbook.xml").decode("utf-8")

    assert 'name="Patents Report"' in wb_xml
    root = ET.fromstring(sheet_xml)
    ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    pane = root.find(".//s:pane", ns)
    assert pane is not None and pane.attrib.get("ySplit") == "1" and pane.attrib.get("state") == "frozen"
    af = root.find(".//s:autoFilter", ns)
    assert af is not None and af.attrib.get("ref") == "A1:E2"

    rows = root.findall(".//s:sheetData/s:row", ns)
    assert len(rows) == 2
    headers = [c.findtext(".//s:t", default="", namespaces=ns) for c in rows[0].findall("s:c", ns)]
    assert headers == ["S.No", "Patent Title", "Patent Number", "Grant Date", "Authors Name & Department"]

    data_cells = rows[1].findall("s:c", ns)
    # S.No is numeric 1
    assert data_cells[0].findtext("s:v", namespaces=ns) == "1"
    assert data_cells[1].findtext(".//s:t", namespaces=ns) == "Adaptive Smart Grid Controller"
    assert data_cells[2].findtext(".//s:t", namespaces=ns) == "512345"
    # Grant date is stored as Excel serial integer, NOT inline string
    assert data_cells[3].attrib.get("t") is None
    assert data_cells[3].findtext("s:v", namespaces=ns) == str((dt.date(2024, 10, 22) - dt.date(1899, 12, 30)).days)
    authors_text = data_cells[4].findtext(".//s:t", namespaces=ns)
    assert "Dr. Arun Kumar" in authors_text and "CSE" in authors_text
    assert "John Doe (External)" in authors_text


def test_xlsx_empty_grant_date_stays_empty():
    out = renderers.render_xlsx([_FakeRecord(grant_date=None)])
    with zipfile.ZipFile(io.BytesIO(out)) as zf:
        sheet_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
    root = ET.fromstring(sheet_xml)
    ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    data_cells = root.findall(".//s:sheetData/s:row", ns)[1].findall("s:c", ns)
    assert data_cells[3].find("s:v", ns) is None
    assert (data_cells[3].findtext(".//s:t", namespaces=ns) or "") == ""


def test_selected_fields_respects_business_columns_and_falls_back():
    out = renderers.render_xlsx([_FakeRecord()], selected_fields=["title", "grant_date"])
    with zipfile.ZipFile(io.BytesIO(out)) as zf:
        root = ET.fromstring(zf.read("xl/worksheets/sheet1.xml"))
    ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    headers = [c.findtext(".//s:t", default="", namespaces=ns) for c in root.findall(".//s:sheetData/s:row", ns)[0].findall("s:c", ns)]
    assert headers == ["Patent Title", "Grant Date"]

    # Unknown technical fields fall back to canonical 5 business columns
    fallback = renderers.render_xlsx([_FakeRecord()], selected_fields=["id", "workflow_state"])
    with zipfile.ZipFile(io.BytesIO(fallback)) as zf:
        root_fb = ET.fromstring(zf.read("xl/worksheets/sheet1.xml"))
    headers_fb = [c.findtext(".//s:t", default="", namespaces=ns) for c in root_fb.findall(".//s:sheetData/s:row", ns)[0].findall("s:c", ns)]
    assert headers_fb == ["S.No", "Patent Title", "Patent Number", "Grant Date", "Authors Name & Department"]


def test_pdf_renders_institutional_layout_and_repeating_headers():
    many_records = [
        _FakeRecord(
            patent_number=f"512{i:03d}",
            title=f"Smart Energy Optimization Invention #{i} With Detailed Control Architecture",
            authors=[f"Dr. Author {i} \u2013 CSE", f"Prof. CoAuthor {i} \u2013 ECE", "External Partner (External)"],
        )
        for i in range(1, 32)
    ]
    pdf_bytes = renderers.render_pdf(many_records, metadata={"filter_summary": "Department: CSE"})
    assert pdf_bytes.startswith(b"%PDF-")

    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        assert doc.page_count >= 2
        for page_idx in range(doc.page_count):
            txt = doc[page_idx].get_text()
            assert "Patent Title" in txt
            assert "Authors Name & Department" in txt
            assert f"Page {page_idx + 1} of {doc.page_count}" in txt
        first_txt = doc[0].get_text()
        assert "Faculty Patent Collection & Verification Portal" in first_txt
        assert "Total Records: 31" in first_txt
        assert "22-10-2024" in first_txt
    finally:
        doc.close()


def test_pdf_empty_dataset_renders_clean_empty_state():
    pdf_bytes = renderers.render_pdf([])
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        assert doc.page_count == 1
        txt = doc[0].get_text()
        assert "Total Records: 0" in txt
        assert "No patent records match" in txt
        assert "Page 1 of 1" in txt
    finally:
        doc.close()
