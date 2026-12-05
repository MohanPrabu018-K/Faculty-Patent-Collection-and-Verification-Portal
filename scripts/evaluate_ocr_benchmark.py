"""Deterministic ground-truth validator & split-category OCR benchmark evaluator.

Rules enforced:
1. Validates manifest consistency invariants:
   - APPLICATION_PUBLICATION_NO_GRANT must have is_granted=False, actual_grant_date=None,
     patent_number=None, and filing_date != actual_grant_date semantics.
   - GRANTED_PATENT must have is_granted=True, patent_number, and actual_grant_date.
   - AMBIGUOUS_MULTI_RECORD_GRANT_TABLE must have is_granted="AMBIGUOUS_MULTI_RECORD".
2. Reports NONE_OK strictly for genuinely non-granted application publications
   (never merges AMBIGUOUS_MULTI_RECORD_GRANT_TABLE into NONE_OK).
3. Evaluates every jurisdictional category separately rather than blending them
   into a single misleading headline number:
   - Indian Application Publications (IN-01..12)
   - Indian Tabular Grant Registers (IN-13..15)
   - Indian Granted Patent Certificates (IN-GRANT-01..10)
   - European Granted Patents (INT-01..05)
   - WIPO/PCT Application Publications (INT-06..08)
   - US Granted Patents (GP-01..06)
   - US Application Publications (GP-07)
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from statistics import median
from typing import Any


def norm_str(s: str | None) -> str:
    if not s:
        return ""
    s = re.sub(r"\s+", " ", s.strip().lower())
    s = re.sub(r"[^\w\s]", "", s)
    return re.sub(r"\s+", " ", s).strip()


def norm_id(s: str | None) -> str:
    if not s:
        return ""
    s = re.sub(r"[^A-Z0-9]", "", s.upper())
    m = re.match(r"^([A-Z]{2})0+(\d.*)$", s)
    return f"{m.group(1)}{m.group(2)}" if m else s


def _name_match(a: str, b: str) -> bool:
    if a == b:
        return True
    ta = set(a.split())
    tb = set(b.split())
    return bool(ta and tb and (ta == tb or (len(ta & tb) >= min(len(ta), len(tb)) and len(ta & tb) >= 2)))


def validate_manifest_entries(manifest: list[dict[str, Any]]) -> None:
    """Assert ground-truth integrity across all manifest entries."""
    seen_ids: set[str] = set()
    for entry in manifest:
        did = entry["dataset_id"]
        assert did not in seen_ids, f"Duplicate dataset_id {did}"
        seen_ids.add(did)
        cat = entry["document_category"]
        if cat == "APPLICATION_PUBLICATION_NO_GRANT":
            assert entry.get("is_granted") is False, f"{did}: non-grant must set is_granted=False"
            assert entry.get("actual_grant_date") is None, f"{did}: non-grant must have actual_grant_date=None"
            assert entry.get("patent_number") is None, f"{did}: non-grant must have patent_number=None"
            assert entry.get("filing_date"), f"{did}: application pub must have verified filing_date"
            assert entry.get("filing_date") != entry.get("actual_grant_date")
        elif cat == "GRANTED_PATENT":
            assert entry.get("is_granted") is True, f"{did}: grant must set is_granted=True"
            assert entry.get("patent_number"), f"{did}: granted patent must have patent_number"
            assert entry.get("actual_grant_date"), f"{did}: granted patent must have actual_grant_date"
        elif cat == "AMBIGUOUS_MULTI_RECORD_GRANT_TABLE":
            assert entry.get("is_granted") == "AMBIGUOUS_MULTI_RECORD", f"{did}: expected AMBIGUOUS_MULTI_RECORD"
            assert entry.get("actual_grant_date") is None
        else:
            raise AssertionError(f"{did}: invalid document_category {cat}")


def category_bucket(entry: dict[str, Any]) -> str:
    jur = entry["jurisdiction"]
    cat = entry["document_category"]
    if cat == "AMBIGUOUS_MULTI_RECORD_GRANT_TABLE":
        return "IN_TABULAR_GRANT_REGISTER"
    if jur == "IN" and cat == "APPLICATION_PUBLICATION_NO_GRANT":
        return "IN_APPLICATION_PUBLICATION"
    if jur == "IN" and cat == "GRANTED_PATENT":
        return "IN_GRANTED_PATENT"
    if jur == "EP" and cat == "GRANTED_PATENT":
        return "EP_GRANTED_PATENT"
    if jur == "WO" and cat == "APPLICATION_PUBLICATION_NO_GRANT":
        return "WO_APPLICATION_PUBLICATION"
    if jur == "US" and cat == "GRANTED_PATENT":
        return "US_GRANTED_PATENT"
    if jur == "US" and cat == "APPLICATION_PUBLICATION_NO_GRANT":
        return "US_APPLICATION_PUBLICATION"
    return f"{jur}_{cat}"


def score_entry(gt: dict[str, Any], res: dict[str, Any]) -> dict[str, Any]:
    cd = res.get("canonical_data") or {}
    cat = gt["document_category"]
    is_granted = gt["is_granted"]

    # Title
    ocr_title = cd.get("title")
    gt_title = gt["patent_title"]
    if cat == "AMBIGUOUS_MULTI_RECORD_GRANT_TABLE":
        title_stat = "AMBIGUOUS_TABULAR"
    elif not ocr_title:
        title_stat = "MISSING"
    elif ocr_title.strip() == gt_title.strip():
        title_stat = "EXACT"
    elif norm_str(ocr_title) == norm_str(gt_title):
        title_stat = "NORM_MATCH"
    else:
        title_stat = "WRONG"

    # Patent Number
    ocr_pat = cd.get("patent_number")
    if is_granted is True:
        if not ocr_pat:
            pat_stat = "MISSING"
        elif str(ocr_pat) == str(gt["patent_number"]):
            pat_stat = "EXACT"
        elif norm_id(str(ocr_pat)) == norm_id(str(gt["patent_number"])):
            pat_stat = "NORM_MATCH"
        else:
            pat_stat = "WRONG"
    elif is_granted is False:
        pat_stat = "FALSE_POS" if ocr_pat else "NONE_OK"
    else:  # AMBIGUOUS_MULTI_RECORD
        pat_stat = "HALLUCINATED" if ocr_pat else "SUPPRESSED_OK"

    # Application Number
    ocr_app = cd.get("application_number")
    gt_app = gt.get("application_number")
    if cat == "AMBIGUOUS_MULTI_RECORD_GRANT_TABLE":
        app_stat = "HALLUCINATED" if ocr_app else "SUPPRESSED_OK"
    elif gt_app and gt_app != "UNVERIFIED":
        if not ocr_app:
            app_stat = "MISSING"
        elif norm_id(str(ocr_app)) == norm_id(str(gt_app)) or str(ocr_app) == str(gt_app):
            app_stat = "EXACT"
        else:
            app_stat = "WRONG"
    else:
        app_stat = "UNVERIFIED"

    # Filing Date
    ocr_filing = cd.get("filing_date")
    gt_filing = gt.get("filing_date")
    if cat == "AMBIGUOUS_MULTI_RECORD_GRANT_TABLE":
        filing_stat = "HALLUCINATED" if ocr_filing else "SUPPRESSED_OK"
    elif gt_filing:
        if not ocr_filing:
            filing_stat = "MISSING"
        elif str(ocr_filing)[:10] == gt_filing:
            filing_stat = "EXACT"
        else:
            filing_stat = "WRONG"
    else:
        filing_stat = "NA"

    # Publication Date
    ocr_pub = cd.get("published_date")
    gt_pub = gt.get("publication_date")
    if cat == "AMBIGUOUS_MULTI_RECORD_GRANT_TABLE":
        pub_stat = "NA"
    elif gt_pub:
        if not ocr_pub:
            pub_stat = "MISSING"
        elif str(ocr_pub)[:10] == gt_pub:
            pub_stat = "EXACT"
        else:
            pub_stat = "WRONG"
    else:
        pub_stat = "NA"

    # Grant Date
    ocr_grant = cd.get("grant_date")
    if is_granted is True:
        if not ocr_grant:
            grant_stat = "MISSING"
        elif str(ocr_grant)[:10] == gt["actual_grant_date"]:
            grant_stat = "EXACT"
        else:
            grant_stat = "WRONG"
    elif is_granted is False:
        # Strict check: non-granted publication must yield NONE_OK (never filing_date or pub_date)
        grant_stat = "FALSE_POS" if ocr_grant else "NONE_OK"
    else:  # AMBIGUOUS_MULTI_RECORD
        grant_stat = "HALLUCINATED" if ocr_grant else "SUPPRESSED_OK"

    # Inventors
    ocr_invs = cd.get("inventors") or []
    gt_invs = gt.get("inventors") or []
    inv_Applicable = (cat != "AMBIGUOUS_MULTI_RECORD_GRANT_TABLE")
    if inv_Applicable and len(gt_invs) > 0:
        gt_set = {norm_str(x) for x in gt_invs if norm_str(x)}
        ocr_set = {norm_str(x) for x in ocr_invs if norm_str(x)}
        matched_gt: set[str] = set()
        matched_ocr: set[str] = set()
        for oi in ocr_set:
            for gi in gt_set:
                if gi not in matched_gt and _name_match(oi, gi):
                    matched_gt.add(gi)
                    matched_ocr.add(oi)
                    break
        tp = len(matched_ocr)
        fp = len(ocr_set) - tp
        fn = len(gt_set) - len(matched_gt)
        inv_exact = (fp == 0 and fn == 0)
    elif inv_Applicable and len(gt_invs) == 0:
        # Pre-2024 Indian certificates list Patentee only, not Inventors -> verify no institutional leakage
        tp = fn = 0
        fp = len([x for x in ocr_invs if norm_str(x)])
        inv_exact = (fp == 0)
    else:
        tp = fp = fn = 0
        inv_exact = False

    return {
        "dataset_id": gt["dataset_id"],
        "bucket": category_bucket(gt),
        "is_granted": is_granted,
        "is_scanned": gt["is_scanned"],
        "title_stat": title_stat,
        "pat_stat": pat_stat,
        "app_stat": app_stat,
        "filing_stat": filing_stat,
        "pub_stat": pub_stat,
        "grant_stat": grant_stat,
        "inv_has_gt": len(gt_invs) > 0,
        "inv_tp": tp,
        "inv_fp": fp,
        "inv_fn": fn,
        "inv_exact": inv_exact,
        "elapsed": res.get("elapsed_total_s"),
    }


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    nt = [r for r in rows if r["is_granted"] != "AMBIGUOUS_MULTI_RECORD"]
    gr = [r for r in rows if r["is_granted"] is True]
    ng = [r for r in rows if r["is_granted"] is False]
    amb = [r for r in rows if r["is_granted"] == "AMBIGUOUS_MULTI_RECORD"]
    apps = [r for r in rows if r["app_stat"] in ("EXACT", "MISSING", "WRONG")]
    fils = [r for r in rows if r["filing_stat"] in ("EXACT", "MISSING", "WRONG")]
    pubs = [r for r in rows if r["pub_stat"] in ("EXACT", "MISSING", "WRONG")]
    inv_gt = [r for r in nt if r["inv_has_gt"]]
    inv_nogt = [r for r in nt if not r["inv_has_gt"]]
    tp = sum(r["inv_tp"] for r in inv_gt)
    fp = sum(r["inv_fp"] for r in inv_gt)
    fn = sum(r["inv_fn"] for r in inv_gt)
    times = [r["elapsed"] for r in rows if r["elapsed"] is not None]
    out: dict[str, Any] = {"n": len(rows)}
    if nt:
        out["title_norm"] = f"{sum(1 for r in nt if r['title_stat'] in ('EXACT', 'NORM_MATCH'))}/{len(nt)}"
        out["title_exact"] = f"{sum(1 for r in nt if r['title_stat'] == 'EXACT')}/{len(nt)}"
    if gr:
        out["pat_exact"] = f"{sum(1 for r in gr if r['pat_stat'] == 'EXACT')}/{len(gr)}"
        out["grant_exact"] = f"{sum(1 for r in gr if r['grant_stat'] == 'EXACT')}/{len(gr)}"
    if ng:
        out["nongrant_pat_fp"] = f"{sum(1 for r in ng if r['pat_stat'] == 'FALSE_POS')}/{len(ng)}"
        out["nongrant_grant_fp"] = f"{sum(1 for r in ng if r['grant_stat'] == 'FALSE_POS')}/{len(ng)}"
        out["nongrant_none_ok"] = f"{sum(1 for r in ng if r['grant_stat'] == 'NONE_OK')}/{len(ng)}"
    if amb:
        out["tabular_suppressed_ok"] = f"{sum(1 for r in amb if r['pat_stat'] == 'SUPPRESSED_OK' and r['grant_stat'] == 'SUPPRESSED_OK')}/{len(amb)}"
    if apps:
        out["app_exact"] = f"{sum(1 for r in apps if r['app_stat'] == 'EXACT')}/{len(apps)}"
    if fils:
        out["filing_exact"] = f"{sum(1 for r in fils if r['filing_stat'] == 'EXACT')}/{len(fils)}"
    if pubs:
        out["pub_date_exact"] = f"{sum(1 for r in pubs if r['pub_stat'] == 'EXACT')}/{len(pubs)}"
    if inv_gt:
        out["inv_docs_exact"] = f"{sum(1 for r in inv_gt if r['inv_exact'])}/{len(inv_gt)}"
        out["inv_tp_fp_fn"] = f"{tp}/{fp}/{fn}"
        out["inv_prec"] = round(tp / (tp + fp), 4) if (tp + fp) else None
        out["inv_rec"] = round(tp / (tp + fn), 4) if (tp + fn) else None
    if inv_nogt:
        out["no_inv_leak_ok"] = f"{sum(1 for r in inv_nogt if r['inv_exact'])}/{len(inv_nogt)}"
    if times:
        out["total_s"] = round(sum(times), 2)
        out["median_s"] = round(median(times), 2)
    return out


def evaluate_suite(manifest_path: Path, results_path: Path) -> dict[str, Any]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    validate_manifest_entries(manifest)
    results = {r["dataset_id"]: r for r in json.loads(results_path.read_text(encoding="utf-8"))}
    scored = [score_entry(gt, results[gt["dataset_id"]]) for gt in manifest if gt["dataset_id"] in results]
    by_bucket: dict[str, Any] = {}
    for bkt in sorted({r["bucket"] for r in scored}):
        by_bucket[bkt] = summarize([r for r in scored if r["bucket"] == bkt])
    return {"overall": summarize(scored), "by_category": by_bucket, "rows": scored}


if __name__ == "__main__":
    pairs = sys.argv[1:]
    if len(pairs) < 2 or len(pairs) % 2 != 0:
        print("Usage: evaluate_ocr_benchmark.py <manifest1.json> <results1.json> [<manifest2.json> <results2.json> ...]")
        raise SystemExit(2)
    for i in range(0, len(pairs), 2):
        res = evaluate_suite(Path(pairs[i]), Path(pairs[i + 1]))
        print(f"=== {pairs[i + 1]} ===")
        print(json.dumps({"overall": res["overall"], "by_category": res["by_category"]}, indent=2))
