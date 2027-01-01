"""Rebuild reports locally without new retrieval or provider calls."""

import csv
import hashlib
import json
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

from agents.enricher.evaluation.evidence_grading import item, totals
from benchmarks.reliability.run import ROOT, read, save

OUT = ROOT
BASE = ROOT / "frozen"
REVIEW = Path(__file__).with_name("domain_reviews.json")


def table(name, rows):
    if not rows:
        return
    with (OUT / name).open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0].keys())
        writer.writeheader()
        for row in rows:
            writer.writerow(
                {
                    k: json.dumps(v, ensure_ascii=False)
                    if isinstance(v, (dict, list))
                    else "N/A"
                    if v is None
                    else v
                    for k, v in row.items()
                }
            )


def read_cache():
    with closing(
        sqlite3.connect(
            (BASE / "query_cache.sqlite").resolve().as_uri() + "?mode=ro&immutable=1",
            uri=True,
        )
    ) as db:
        return {
            q: json.loads(v)
            for q, v in db.execute("select query,results_json from query_cache")
        }


def evaluate(arm, refs, reviews, legacy=False):
    if arm == "holdout" and (ROOT / "holdout_sanitized/results.json").exists():
        arm = "holdout_sanitized"
    raw = read(ROOT / arm / "results.json")
    cache = read_cache() if arm == "frozen" else None
    rows = []
    for row, ref in zip(raw["records"], refs, strict=True):
        assert row["input"]["company_id"] == ref["company_id"]
        if arm.startswith("holdout"):
            from agents.enricher.evaluation.scoring import blind_job

            if row["input"] != blind_job(ref, "bronze-hard")[0].model_dump():
                raise ValueError(
                    "Mask changed. Run holdout --repair-mask before grading."
                )
        review = reviews.get(ref["company_id"], {})
        if review and review["reference"] != ref["domain"]:
            raise ValueError("stale review")
        rows.append(item(row, ref, review, legacy, cache))
    metrics = totals(rows, raw["elapsed"])
    if legacy:
        metrics["extraction"] = {"legacy_grades": True}
    return rows, metrics


def report_rows(before, replay, after):
    companies, fields, unresolved, web, contacts = [], [], [], [], []
    reasons = {
        "NOT_DISCOVERED": "No matching host in observed returned links",
        "FILTERED_BEFORE_VISIT": "Failed pre-fetch eligibility",
        "HTTP_FAILURE": "Rate-limited or unavailable response, see event stage",
        "OWNERSHIP_NOT_VERIFIED": "Named page lacked an ownership signal",
        "ALTERNATE_DOMAIN_PENDING_REVIEW": "Different predicted host requires independent review",
        "INSUFFICIENT_TRACE_DATA": "No conclusive event",
        "DNS_FAILURE": "Host lookup failed before page request",
        "RECOVERED": "Reference site returned",
    }
    changes = {
        "OWNERSHIP_NOT_VERIFIED": "Full brand comparison or independently corroborated local ownership",
        "NOT_DISCOVERED": "Unquoted objectives, source channels, email pivot and DNS",
        "HTTP_FAILURE": "Preserve exact stage, defer host and search supporting channels",
        "FILTERED_BEFORE_VISIT": "Branch scope and regional discovery",
        "ALTERNATE_DOMAIN_PENDING_REVIEW": "Separate evidence review",
    }
    with (OUT / "candidate_decisions.jsonl").open("w", encoding="utf8") as log:
        for a, b, c in zip(before, replay, after, strict=True):
            common = dict(company_id=a["company_id"], company=a["company"])
            for run, x in [("frozen", b), ("cold", c)]:
                for d in x["candidates"]:
                    log.write(
                        json.dumps(dict(**common, run=run, **d), ensure_ascii=False)
                        + "\n"
                    )
                d = x["reference_candidate"] or {}
                web.append(
                    dict(
                        **common,
                        run=run,
                        reference=x["reference_domain"],
                        predicted=x["website"]["prediction"],
                        decision=x["website"]["decision"],
                        stage=x["stage"],
                        queries=d.get("queries"),
                        best_rank=x["rank"],
                        eligible=d.get("eligible"),
                        attempted=d.get("visit_attempted"),
                        dns=d.get("dns"),
                        robots=d.get("robots"),
                        events=d.get("pages"),
                        signals=d.get("positive_signals"),
                        reasons=d.get("rejection_reasons"),
                    )
                )
                contacts.extend(dict(**common, run=run, **t) for t in x["contacts"])
            reason = reasons.get(a["stage"], a["stage"] or "No website reference")
            change = changes.get(
                a["stage"], "Channel-specific search and candidate isolation"
            )
            uncertainty = (
                "Branch or ownership remains unresolved"
                if c["stage"] not in (None, "RECOVERED")
                else "Contact differences and claims need independent review"
            )
            if c["website"]["decision"] == "VERIFIED_ALTERNATIVE":
                uncertainty = "Alternative supported for this office only"
                change = "Separate independent domain review"
            companies.append(
                dict(
                    **common,
                    reference=a["reference_domain"],
                    original=a["website"]["prediction"],
                    improved=c["website"]["prediction"],
                    original_identity=a["identity"],
                    improved_identity=c["identity"],
                    original_stage=a["stage"],
                    improved_stage=c["stage"],
                    original_stop=a["stop"],
                    improved_stop=c["stop"],
                    root_cause=reason,
                    fix=change,
                    uncertainty=uncertainty,
                )
            )
            for old, graded, new in zip(
                a["fields"], b["fields"], c["fields"], strict=True
            ):
                key = old["field"]
                fields.append(
                    dict(
                        **common,
                        field=key,
                        reference=old["reference"],
                        original=old["prediction"],
                        original_source=old["source"],
                        original_decision=old["decision"],
                        replay_decision=graded["decision"],
                        improved=new["prediction"],
                        source=new["source"],
                        improved_decision=new["decision"],
                        improved_verified=new["verified"],
                        legacy_improved_match=new["legacy_match"],
                        original_verified=old["verified"],
                        evidence_assessment=new["detail"],
                    )
                )
                for run, f in [("replay", graded), ("cold", new)]:
                    if f["prediction"] and not f["matched"] and key != "domain":
                        unresolved.append(
                            dict(
                                **common,
                                run=run,
                                field=key,
                                reference=f["reference"],
                                prediction=f["prediction"],
                                source=f["source"],
                                decision=f["decision"],
                                verified_by_pipeline=f["verified"],
                                review="pending",
                            )
                        )
    table("company_comparison.csv", companies)
    table("field_level_comparison.csv", fields)
    table("domain_failure_funnel.csv", web)
    table("contact_failure_funnel.csv", contacts)
    table("unresolved_reference_review.csv", unresolved)


def write_details(name, rows):
    save(
        OUT / f"{name}_company_metrics.json",
        [
            dict(
                **{
                    k: v
                    for k, v in x.items()
                    if k not in ("candidates", "evidence", "events")
                },
                metrics=totals([x]),
            )
            for x in rows
        ],
    )


def main():
    for name, expected in read(BASE / "sha256.json").items():
        assert hashlib.sha256((BASE / name).read_bytes()).hexdigest() == expected, name
    refs = read(BASE / "gold_100.json")[:10]
    reviews = {x["company_id"]: x for x in read(REVIEW)["decisions"]}
    save(
        OUT / "reviewed_references_v2.json",
        dict(
            version=1,
            records=[
                dict(
                    original=ref,
                    review=reviews.get(
                        ref["company_id"],
                        dict(
                            accepted_domains=[ref["domain"]] if ref["domain"] else [],
                            alternate_domains=[],
                            pending_review_domains=[],
                            historical_domains=[],
                            rejected_domains=[],
                            independent_source=None,
                            review_date=None,
                            reviewer=None,
                            scope=[ref["country"], ref["city"]],
                            freshness=None,
                            reviewer_decision="UNREVIEWED",
                        ),
                    ),
                )
                for ref in refs
            ],
        ),
    )
    a, ma = evaluate("frozen", refs, {}, True)
    b, mb = evaluate("frozen", refs, reviews)
    c, mc = evaluate("cold", refs, reviews)
    assert ma["fields"]["matched"] == 10 and ma["fields"]["references"] == 53
    save(OUT / "baseline_metrics.json", ma)
    save(OUT / "evaluator_v2_replay_metrics.json", mb)
    save(OUT / "improved_metrics.json", mc)
    save(OUT / "improved_legacy_metrics.json", evaluate("cold", refs, {}, True)[1])
    write_details("replay", b)
    write_details("cold", c)
    report_rows(a, b, c)
    ablation = []
    for arm in ["guess", "dns_guess", "cold", "warm", "holdout"]:
        path = ROOT / arm / "results.json"
        if not path.exists():
            continue
        rows, stats = evaluate(
            arm, read(ROOT / "holdout.json") if arm == "holdout" else refs, reviews
        )
        save(OUT / f"{arm}_metrics.json", stats)
        if arm == "holdout":
            write_details(arm, rows)
            groups = Counter(
                "no_domain"
                if not x["reference_domain"]
                else "not_visited"
                if not x["selected"]
                else "accessible"
                if (x["reference_candidate"] or {}).get("fetch_success")
                else "failed"
                for x in rows
            )
            save(OUT / "accessibility_strata.json", groups)
            table(
                "holdout_review.csv",
                [
                    dict(company_id=x["company_id"], company=x["company"], **f)
                    for x in rows
                    for f in x["fields"]
                    if f["prediction"] and not f["matched"]
                ],
            )
        else:
            steps = [
                t
                for r in read(path)["records"]
                for t in r["result"]["action_trace"]
                if t["reason"] == "generated domain"
            ]
            ablation.append(
                dict(
                    arm=arm,
                    guesses=len(steps),
                    guess_page_attempts=sum(t["cost"]["page_attempts"] for t in steps),
                    queries=sum(x["queries"] for x in rows),
                    visits=sum(x["attempts"] for x in rows),
                    verified_contacts=stats["business"]["verified_contacts"],
                    verified_contact_recall=stats["business"][
                        "verified_contact_recovery"
                    ],
                    verified_sites=stats["verification"]["ownership"]["matched"],
                    seconds=stats["operational"]["wall_seconds"],
                )
            )
    table("ablation.csv", ablation)
    for metrics in (ma, mb, mc):
        print(
            metrics["fields"],
            metrics["contacts"]["precision"],
            metrics["retrieval"]["funnel"],
        )


if __name__ == "__main__":
    main()
