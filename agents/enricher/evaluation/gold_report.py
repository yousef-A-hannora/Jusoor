"""Score checkpointed Bronze-hard runs without making any external requests."""

import argparse
import csv
import json
import math
import statistics
from collections import Counter
from pathlib import Path

from agents.enricher.evaluation.scoring import mask_record, score_item
from agents.enricher.evaluation.settings import MODEL
from agents.enricher.rules.normalize import compute_data_level
from shared.schemas.enrichment_schemas import EnrichmentResult

# SovereignEG listing on 2026-12-24, EGP per million tokens.
PRICES = {"input": 2.90, "cached": 0.14, "output": 17.40}
PRICING_URL = "https://sovereigneg.com/models/SovereignEG%2FQwen4-35B-A3B"


def estimate(usage):
    cached = usage.get("cached_prompt_tokens", 0)
    return ((usage.get("prompt_tokens", 0) - cached) * PRICES["input"]
            + cached * PRICES["cached"] + usage.get("completion_tokens", 0) * PRICES["output"]) / 1e6


def ratio(n, d):
    return n / d if d else None


def classify(rec, result, decision):
    _, masked = mask_record(rec, "bronze-hard")
    item = score_item(rec, masked, "bronze-hard", result)
    scores = item.field_scores
    for field in ("industry", "description"):
        if field in scores and scores[field]["recovered"]:
            value = decision.get(field)
            # Some JSON-mode responses wrap a single boolean in an array.
            if isinstance(value, list) and len(value) == 1:
                value = value[0]
            scores[field]["match"] = value if isinstance(value, bool) else None
    contact = any(scores.get(k, {}).get("match") for k in ("phone", "email"))
    industry = scores.get("industry", {}).get("match") is True
    description = scores.get("description", {}).get("match") is True
    verified = bool(item.promoted and contact and industry and (result.new_level == "silver" or description))
    row = dict(company_id=rec["company_id"], country=rec["country"], company_name=rec["company_name"],
               eligible=compute_data_level(rec) == "gold", tier=result.new_level,
               promoted=item.promoted, contact_match=bool(contact), industry_match=industry,
               description_match=description, verified=verified, seconds=result.seconds,
               queries=len(result.queries_used), notes=" | ".join(result.notes))
    for field, data in scores.items():
        row[field] = ("missing" if not data["recovered"] else "ungraded" if data["match"] is None
                      else "match" if data["match"] else "mismatch")
    return row


def summarize(rows):
    eligible = [r for r in rows if r["eligible"]]
    verified = sum(r["verified"] for r in eligible)
    promoted = sum(r["promoted"] for r in eligible)
    usage, grading = Counter(), Counter()
    for r in rows:
        usage.update(r["usage"])
        grading.update(r["grading"])
    fields = {}
    for k in ("phone", "email", "website", "domain", "description", "industry"):
        counts = Counter(r[k] for r in eligible if k in r)
        masked = sum(counts.values())
        filled = masked - counts["missing"]
        fields[k] = dict(masked=masked, filled=filled, matched=counts["match"], ungraded=counts["ungraded"],
                         precision=ratio(counts["match"], filled - counts["ungraded"]),
                         recall=ratio(counts["match"], masked))
    times = sorted(r["seconds"] for r in rows)
    return dict(attempted=len(rows), eligible=len(eligible), promoted=promoted, verified=verified,
                verified_gold=sum(r["verified"] and r["tier"] == "gold" for r in eligible),
                verified_yield=ratio(verified, len(eligible)), promotion_precision=ratio(verified, promoted),
                eligible_tiers=Counter(r["tier"] for r in eligible), fields=fields,
                median_seconds=statistics.median(times), p95_seconds=times[math.ceil(len(times)*.95)-1],
                queries=sum(r["queries"] for r in rows), enrichment=usage, grading=grading,
                enrichment_egp=estimate(usage), grading_egp=estimate(grading),
                total_egp=estimate(usage + grading),
                enrichment_per_verified_egp=ratio(estimate(usage), verified),
                total_per_verified_egp=ratio(estimate(usage + grading), verified))


def report(out):
    def read(name):
        return json.loads((out / name).read_text(encoding="utf8"))

    manifest = read("manifest.json")
    if manifest["model"] != MODEL or manifest["mode"] != "bronze-hard":
        raise ValueError("Check model pricing and scoring mode")
    rows = []
    for rec in manifest["records"]:
        cid = rec["company_id"]
        result = EnrichmentResult.model_validate(read(f"{cid}.json"))
        assert result.company_id == cid
        judge = {}
        if any(rec.get(k) and k in result.filled for k in ("industry", "description")):
            judge = read(f"{cid}.judge.json")
        row = classify(rec, result, judge.get("decision", {}))
        row.update(usage=result.llm_usage, grading=judge.get("usage", {}))
        rows.append(row)
    summary = summarize(rows)
    summary["countries"] = {cc: summarize([r for r in rows if r["country"] == cc])
                            for cc in sorted({r["country"] for r in rows})}
    summary.update(model=MODEL, prices_egp_per_million=PRICES, pricing_url=PRICING_URL)
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf8")
    with (out / "audit.csv").open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=list(dict.fromkeys(k for r in rows for k in r)))
        writer.writeheader()
        for row in rows:
            writer.writerow({k: ("'" + v if isinstance(v, str) and v.startswith(("=", "+", "-", "@")) else v)
                             for k, v in row.items()})
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    report(parser.parse_args().out)


if __name__ == "__main__":
    main()
