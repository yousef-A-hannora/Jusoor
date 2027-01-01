"""Report the recorded baseline and exploratory arms without exposing labels to the agent."""

import csv
import json
from pathlib import Path
from statistics import median
from collections import Counter
from unittest.mock import Mock
from types import SimpleNamespace

from benchmarks.archive.freeze import ROOT
from benchmarks.archive.run import load
from agents.enricher.evaluation.reference_fields import web
from agents.enricher.integrations.search import SearxngSearchTool
from agents.enricher.workflow.adaptive import AdaptivePipeline
from agents.enricher.workflow.context import CompanyContext
from shared.schemas.enrichment_schemas import EnrichmentJob

OUT = Path("artifacts/website_ownership")
BASE = Path("artifacts/enricher_benchmark_model/confirm/improved")


def write(name, rows):
    with (OUT / name).open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)


def main():
    refs = load(ROOT / "gold_100.json")
    labels = {r["company_id"]: r for r in refs}
    diagnostic = load(Path("artifacts/website_diagnostics/dashboard_data.json"))
    blocked = [r for r in diagnostic["companies"] if r["primary_failure_stage"] == "PLANNER_DECISION_FAILURE"]
    assert len(blocked) == 19
    rankings = {}
    jobs = {j["company_id"]: j for j in load(ROOT / "inputs.json")}
    for row in blocked:
        cid = row["company_id"]
        panel = load(ROOT / "panel" / f"{cid}.json")
        ctx = CompanyContext(EnrichmentJob(**jobs[cid]), exploratory_limit=5)
        search = SearxngSearchTool(pause_seconds=0)
        search.http.get = Mock()
        search.http.get.return_value.json.return_value = {
            "results": panel["results"],
            "unresponsive_engines": panel["errors"],
        }
        AdaptivePipeline._search(SimpleNamespace(search_tool=search), ctx, panel["q"])
        ordered = sorted(
            (
                u
                for u in ctx.exploratory_scores
                if not ctx.ownership_hint(u) and ctx.exploratory_scores[u][0] >= 45
            ),
            key=lambda u: (-ctx.exploratory_scores[u][0], ctx.exploratory_scores[u][1]),
        )
        rankings[cid] = next((i for i, u in enumerate(ordered, 1) if web(u) == row["reference_domain"]), None)
    arms, cases, review = [], [], []
    for arm, folder in {
        "A": BASE,
        **{a: OUT / f"P{n}" / "live/improved" for a, n in zip("BCD", (1, 3, 5))},
    }.items():
        if not (folder / "scores.json").exists():
            continue
        scored = {s["company_id"]: s["field_scores"] for s in load(folder / "scores.json")}
        records = {cid: load(folder / f"{cid}.json") for cid in labels}
        assert all(
            not r["gaps"] and r["result"]["queries_used"] == [load(ROOT / "panel" / f"{cid}.json")["q"]]
            for cid, r in records.items()
        )
        correct = {cid for cid, s in scored.items() if s.get("website", {}).get("match")}
        if arm == "A":
            original = correct
            base_scores = scored
        predictions = {
            cid: r["result"]["filled"]["website"]
            for cid, r in records.items()
            if "website" in r["result"]["filled"]
        }
        if arm == "A":
            original_domains = {cid: web(p["value"]) for cid, p in predictions.items()}
        labeled = set(predictions) & {cid for cid, r in labels.items() if r.get("website")}
        fields = [f for s in scored.values() for f in s.values()]
        matched = sum(f["match"] for f in fields)
        predicted = sum(f["recovered"] for f in fields)
        events = [e for r in records.values() for e in r["events"]]
        models = [e for e in events if e["kind"] == "model"]
        times = sorted(r["seconds"] for r in records.values())
        http = [e for e in events if e["kind"] == "http"]
        fresh = [e for e in http if not e["cached"]]
        live_times = sorted(
            r["seconds"]
            for r in records.values()
            if any(e["kind"] == "http" and not e["cached"] for e in r["events"])
        )
        requests = []
        for e in fresh:
            file = OUT / "tapes/http" / (e["key"] + ".json")
            if file.exists():
                requests.append(load(file).get("timings", {}).get("http_attempts"))

        def added(field):
            return sum(
                s.get(field, {}).get("match", False)
                and not base_scores[cid].get(field, {}).get("match", False)
                for cid, s in scored.items()
            )

        arms.append(
            dict(
                arm=arm,
                companies=len(records),
                correct=len(correct),
                recall=len(correct) / 55,
                strict_precision=len(correct) / len(labeled) if labeled else None,
                labeled_predictions=len(labeled),
                reference_disagreements=len(labeled - correct),
                unlabelled_predictions=len(set(predictions) - labeled),
                additional_correct=len(correct - original),
                lost_correct=len(original - correct),
                extra_correct_phones=added("phone"),
                extra_correct_emails=added("email"),
                field_precision=matched / predicted,
                field_recall=matched / len(fields),
                field_f1=2 * matched / (predicted + len(fields)),
                unsafe_gold=sum(
                    r["result"]["verification"].get("promotion_allowed")
                    and r["result"]["verification"].get("proposed_tier") == "gold"
                    and not r["result"]["identity_evidence"]
                    for r in records.values()
                ),
                page_attempts_per_company=len(http) / 100,
                fresh_page_attempts=len(fresh),
                measured_http_attempts=sum(n for n in requests if n is not None),
                fresh_pages_without_http_count=len(fresh) - sum(n is not None for n in requests),
                searches_per_company=sum(len(r["result"]["queries_used"]) for r in records.values()) / 100,
                llm_calls_per_company=len(models) / 100,
                measured_tokens=sum(e["usage"]["total_tokens"] for e in models if e.get("usage")),
                missing_token_calls=sum(not e.get("usage") for e in models),
                median_hybrid_seconds=median(times),
                p95_hybrid_seconds=times[94],
                companies_with_live_fetch=len(live_times),
                median_seconds_live_fetch_subset=median(live_times) if live_times else None,
                p95_seconds_live_fetch_subset=live_times[(95 * len(live_times) + 99) // 100 - 1]
                if live_times
                else None,
                http_per_additional_correct=(len(http) - arms[0]["page_attempts_per_company"] * 100)
                / len(correct - original)
                if correct - original
                else None,
            )
        )
        for cid, p in predictions.items():
            domain = web(p["value"])
            if cid not in labeled or cid not in correct or domain != original_domains.get(cid):
                review.append(
                    dict(
                        arm=arm,
                        company_id=cid,
                        domain=domain,
                        new_association=domain != original_domains.get(cid),
                        expected=web(labels[cid].get("website")),
                        disposition="unadjudicated" if cid not in labeled else "reference disagreement",
                        reasons=records[cid]["result"]["identity_evidence"],
                    )
                )
        for row in blocked:
            cid = row["company_id"]
            r = records[cid]
            target = row["reference_domain"]
            visits = [a for a in r["result"]["action_trace"] if a["action"] in ("visit", "contact_page")]
            idx = next((i for i, a in enumerate(visits) if web(a["target"]) == target), None)
            decision = next(
                (
                    u["decision"]
                    for u in r["result"]["url_records"]
                    if "decision" in u and web(u["resolved_url"]) == target
                ),
                None,
            )
            event = [e for e in r["events"] if e["kind"] == "http"][idx] if idx is not None else {}
            page = {}
            if event:
                for tape_dir in (OUT / "tapes/http", Path("artifacts/enricher_benchmark/tapes/http")):
                    tape = tape_dir / (event["key"] + ".json")
                    if tape.exists():
                        page = load(tape)
                        break
            original_records = load(BASE / f"{cid}.json")
            extra_model_tokens = lambda v: sum(
                e["usage"]["total_tokens"] for e in v["events"] if e["kind"] == "model" and e.get("usage")
            )
            cases.append(
                dict(
                    arm=arm,
                    company_id=cid,
                    company=row["company_name"],
                    domain=target,
                    original_rejection=row["primary_failure_reason"],
                    exploratory_eligible=rankings[cid] is not None,
                    exploratory_rank=rankings[cid],
                    classification="Successfully recovered"
                    if cid in correct
                    else "Identity rejected"
                    if decision
                    else "Fetch failed"
                    if idx is not None and event.get("error")
                    else "Insufficient evidence"
                    if idx is not None
                    else "Still blocked",
                    attempted=idx is not None,
                    visit_order=idx + 1 if idx is not None else None,
                    fetch_error=event.get("error"),
                    http_status=page.get("status"),
                    recorded_http_requests=page.get("timings", {}).get("http_attempts"),
                    fetch_live=(not event["cached"]) if event else None,
                    evidence=decision,
                    accepted_domain=web(predictions.get(cid, {}).get("value")),
                    matched=cid in correct,
                    additional_page_attempts=len(visits)
                    - sum(
                        a["action"] in ("visit", "contact_page")
                        for a in original_records["result"]["action_trace"]
                    ),
                    fetch_seconds=event.get("seconds"),
                    latency_delta_hybrid_seconds=r["seconds"] - original_records["seconds"],
                    additional_measured_tokens=extra_model_tokens(r) - extra_model_tokens(original_records),
                )
            )
    write("experiments.csv", arms)
    write("blocked_19.csv", cases)
    write("reference_review.csv", review)
    report = [
        "# Gold 100 exploratory ownership benchmark",
        "",
        "A is the recorded original gate. B, C and D allow exploratory visits with one, three and five total pages.",
        "Strict website precision uses only predictions with a reference website. Unlabelled predictions are reported separately.",
        "",
        "| Arm | Correct / 55 | Strict precision | Retained baseline matches | Pages / company | Fresh HTTP requests | Field F1 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for r in arms:
        report.append(
            f"| {r['arm']} | {r['correct']}/55 | {r['strict_precision']:.2%} | "
            f"{len(original)-r['lost_correct']}/{len(original)} | {r['page_attempts_per_company']:.2f} | "
            f"{r['measured_http_attempts']} | {r['field_f1']:.2%} |"
        )
    report.extend(["", "## Outcomes for the 19 previously blocked sites", ""])
    for r in arms:
        counts = Counter(c["classification"] for c in cases if c["arm"] == r["arm"])
        assert sum(counts.values()) == 19
        report.append(f"- Arm {r['arm']} had " + ", ".join(f"{v} {k.lower()}" for k, v in counts.items()) + ".")
    if len(arms) == 4 and all(r["additional_correct"] == 0 for r in arms[1:]):
        report.extend([
            "",
            "## Decision",
            "",
            "Keep the original one-page gate and leave exploration disabled by default. "
            "None of the tested exploratory budgets added a strictly matched website. "
            "A future experiment can test independent ownership evidence from the fetched site "
            "without changing the identity threshold.",
        ])
    report.extend([
        "",
        "The CSV files provide request counts, measured token usage, hybrid and live-fetch latency, "
        "individual identity signals and reference disagreements. Live-fetch latency is measured only "
        "for companies with an uncached fetch in that arm, so the samples differ.",
        "",
        (Path(__file__).parent / "reports/OWNERSHIP_EXPERIMENT.md").read_text("utf8"),
    ])
    (OUT/"engineering_report.md").write_text("\n".join(report), "utf8")
    print({a: dict(Counter(row["classification"] for row in cases if row["arm"] == a)) for a in "ABCD"})
    dashboard = Path("artifacts/website_diagnostics/diagnostic_dashboard.html")
    original = dashboard.read_text("utf8").split("<!-- ownership experiments -->")[0]
    from html import escape

    columns = (
        "arm",
        "correct",
        "recall",
        "strict_precision",
        "additional_correct",
        "lost_correct",
        "page_attempts_per_company",
        "fresh_page_attempts",
    )
    summary = (
        "<section><h2>Exploratory website visit experiments</h2><article><table><tr>"
        + "".join(f"<th>{escape(k.replace('_', ' '))}</th>" for k in columns)
        + "</tr>"
    )
    for row in arms:
        summary += "<tr>" + "".join(f"<td>{escape(str(row[k]))}</td>" for k in columns) + "</tr>"
    summary += (
        "</table></article><details><summary>Previously blocked cases</summary><pre>"
        + escape(json.dumps(cases, indent=2, ensure_ascii=False))
        + "</pre></details></section>"
    )
    dashboard.write_text(original + "<!-- ownership experiments -->" + summary, "utf8")
    print(json.dumps(arms, indent=2))


if __name__ == "__main__":
    main()
