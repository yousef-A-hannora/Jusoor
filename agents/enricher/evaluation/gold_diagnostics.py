"""Offline field diagnostics for checkpointed Gold runs."""

import argparse
import json
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

from agents.enricher.evaluation.gold_report import classify
from agents.enricher.rules.normalize import (
    normalize_domain, normalize_email, normalize_phone, phone_candidates,
)
from shared.schemas.enrichment_schemas import EnrichmentResult


def evidence_matches(field, value, country, url, text, structured):
    if field in ("website", "domain"):
        return normalize_domain(value) == normalize_domain(url)
    if field == "phone":
        expected = normalize_phone(value, country)
        return bool(expected and (
            expected == normalize_phone(structured.get("phone"), country)
            or expected in phone_candidates(text, country)
        ))
    if field == "email":
        expected = normalize_email(value, require_generic=False)
        return bool(expected and (expected == normalize_email(structured.get("email"), require_generic=False)
                                  or expected in text.lower()))
    return False


def diagnose(run, records=None):
    manifest = json.loads((run / "manifest.json").read_text(encoding="utf-8"))
    cache = run / "query_cache.sqlite"
    if cache.exists():
        with closing(sqlite3.connect(cache.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            queries = {}
            for query, payload in db.execute("SELECT query, results_json FROM query_cache"):
                queries.setdefault(query, []).extend(json.loads(payload))
    else:
        queries = {}
    rows = []
    for reference in manifest["records"]:
        cid = reference["company_id"]
        if records is not None and cid not in records:
            continue
        result = EnrichmentResult.model_validate_json((run / f"{cid}.json").read_bytes())
        judge = run / f"{cid}.judge.json"
        decision = json.loads(judge.read_text(encoding="utf-8")).get("decision") if judge.exists() else {}
        scores = classify(reference, result, decision or {})
        if not scores["eligible"]:
            continue
        evidence = run / f"{cid}.evidence.json"
        pages = json.loads(evidence.read_text(encoding="utf-8")) if evidence.exists() else []
        hits = [hit for query in result.queries_used for hit in queries.get(query, [])]
        accepted_pages = set(result.pages_read)
        for field in ("website", "domain", "phone", "email", "industry", "description"):
            if field not in scores:
                continue
            status = scores[field]
            reason = status
            if status in ("missing", "mismatch"):
                if field in ("industry", "description"):
                    reason = "semantic_evidence_unverified"
                elif any(evidence_matches(field, reference[field], reference["country"],
                                          page["final_url"], page["text"], page["structured"])
                         for page in pages if page["final_url"] in accepted_pages):
                    reason = "accepted_page_reference_unselected"
                elif field in ("website", "domain") and any(
                    normalize_domain(reference[field]) == normalize_domain(page["url"])
                    for page in pages if page["blocked"] or page["error"]
                ):
                    reason = "reference_fetch_failed"
                elif any(evidence_matches(field, reference[field], reference["country"],
                                          page["final_url"], page["text"], page["structured"])
                         for page in pages if not page["error"] and not page["blocked"]):
                    reason = "fetched_reference_rejected"
                elif any(evidence_matches(field, reference[field], reference["country"],
                                          hit["url"], hit["snippet"], {}) for hit in hits):
                    reason = "search_reference_unselected"
                elif result.queries_used and all(query in queries for query in result.queries_used):
                    reason = "reference_unobserved_in_search_cache"
                else:
                    reason = "insufficient_trace"
            rows.append({"company_id": cid, "field": field, "status": status, "diagnostic": reason})
    return {"fields": dict(Counter(row["status"] for row in rows)),
            "diagnostics": dict(Counter(row["diagnostic"] for row in rows)), "items": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--snapshot", type=Path, help="Restrict diagnostics to these company IDs")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    refs = json.loads(args.snapshot.read_text(encoding="utf-8")) if args.snapshot else None
    result = diagnose(args.run, {r["company_id"] for r in refs} if refs is not None else None)
    args.out.write_text(json.dumps(result, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
