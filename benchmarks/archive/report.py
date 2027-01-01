"""Score immutable paired outputs. No network, model or company database access."""

import csv
import json
import random
import statistics as st
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

from agents.enricher.evaluation.reference_fields import FIELDS, audit, evaluate, web
from benchmarks.archive.freeze import ROOT, digest
from benchmarks.archive.run import dump, load


def ratio(n, d):
    return round(n / d, 6) if d else None


def metric(rows):
    rows = list(rows)
    valid = [r for r in rows if r.get("scorable", True)]
    n = len(valid)
    k = sum(r["recovered"] for r in valid)
    ok = sum(r["match"] for r in valid)
    return dict(
        n=len(rows),
        unscorable=len(rows) - n,
        denominator=n,
        predicted=k,
        matched=ok,
        FP_reference=k - ok,
        FN_reference=n - ok,
        recovery=ratio(k, n),
        precision=ratio(ok, k),
        recall=ratio(ok, n),
        f1=ratio(2 * ok, k + n),
        abstention=ratio(n - k, n),
    )


def table(root, name, rows):
    rows = list(rows)
    if not rows:
        return
    with (root / (name + ".csv")).open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def lines(file, rows):
    file.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), "utf8")


def boot(before, after):
    def triple(items):
        m = metric(items.values())
        return m["matched"], m["predicted"], m["denominator"]

    pairs = [(triple(a), triple(b)) for a, b in zip(before, after)]
    rng = random.Random(42)
    deltas = []
    for i in range(2000):
        sample = rng.choices(pairs, k=len(pairs))

        def f(side):
            m, k, n = map(sum, zip(*(row[side] for row in sample)))
            return 2 * m / (k + n)

        deltas.append(f(1) - f(0))
    return [round(sorted(deltas)[i], 5) for i in (50, 1949)]


def pct(x, p):
    return sorted(x)[max(0, int(len(x) * p + 0.999999) - 1)]


def main(root):
    refs = load(ROOT / "gold_100.json")
    manifest = load(ROOT / "dataset_hashes.json")
    ids = manifest["ids"]
    diagnostic = {2087, 115873, 7143}
    assert ids == [r["company_id"] for r in refs]
    qa = list(audit(refs))
    table(root, "ground_truth_audit", qa)
    dump(root / "dataset_hashes.json", manifest)
    versions = ["baseline", "improved"]
    runs = {}
    errors = []
    timing = []
    tokens = []
    costs = []
    traces = []
    stats = {}
    overview = []
    scenarios = {}
    byfield = []
    bycountry = []
    matrix = []
    for idx, v in enumerate(versions):
        folder = root / "confirm" / v
        rows = [load(folder / f"{cid}.json") for cid in ids]
        assert all(r["result"]["company_id"] == cid and not r["gaps"] for r, cid in zip(rows, ids))
        runs[v] = rows
        lines(root / f"{v}_predictions.jsonl", (r["result"] for r in rows))
        lines(
            root / f"{v}_traces.jsonl",
            (
                dict(company_id=i, trace=r["result"]["action_trace"], events=r["events"])
                for i, r in zip(ids, rows)
            ),
        )
        one = load(folder / "scores.json")
        scenarios["AB"[idx]] = [r["field_scores"] for r in one]
        scenarios["CD"[idx]] = [
            {k: evaluate(k, ref[k], item.get("pred"), ref["country"]) for k, item in fields.items()}
            for ref, fields in zip(refs, scenarios["AB"[idx]])
        ]
        duration = []
        counts = Counter()
        for cid, row in zip(ids, rows):
            res = row["result"]
            calls = [e for e in row["events"] if e["kind"] == "model"]
            valid = [e["usage"] for e in calls if e.get("usage")]
            sums = {
                k: sum(u[k] for u in valid) if len(valid) == len(calls) else None
                for k in ("prompt_tokens", "completion_tokens", "total_tokens")
            }
            tokens.append(
                dict(version=v, company_id=cid, calls=len(calls), measured_calls=len(valid), **sums)
            )
            counts.update(
                dict(
                    calls=len(calls),
                    measured=len(valid),
                    tokens=sum(u["total_tokens"] for u in valid),
                    prompt=sum(u["prompt_tokens"] for u in valid),
                    completion=sum(u["completion_tokens"] for u in valid),
                    queries=len(res["queries_used"]),
                    pages=len(res["pages_read"]),
                )
            )
            for e in row["events"]:
                counts[e["kind"]] += 1
                counts["cached"] += int(e["cached"])
                counts["events"] += 1
                if e.get("error"):
                    errors.append(dict(company_id=cid, version=v, kind=e["kind"], reason=e["error"]))
            counts["model_failed"] += int(any(e.get("error") for e in calls))
            counts["unavailable"] += int(row["panel_error"])
            counts["partial"] += int(res["status"] == "partial")
            counts["empty"] += int(res["status"] == "not_found")
            counts["full"] += int(res["status"] == "enriched")
            policy = res.get("verification", {})
            counts["verified"] += int(
                policy.get("identity_status") == "verified"
                if policy
                else bool(res["identity_evidence"] and res["identity_confidence"] >= 0.82)
            )
            counts["gold"] += int(res["new_level"] == "gold")
            eligible = policy.get("proposed_tier", res["new_level"])
            counts["allowed_gold"] += int(eligible == "gold")
            counts["unsafe"] += int(
                eligible == "gold" and (not res["identity_evidence"] or not res["identity_confidence"])
            )
            counts["unsafe_completeness"] += int(
                res["new_level"] == "gold"
                and (not res["identity_evidence"] or not res["identity_confidence"])
            )
            counts["useful"] += sum(
                a["action"] == "search" and bool(a.get("new_evidence_ids")) for a in res["action_trace"]
            )
            duration.append(row["seconds"])
            timing.append(
                dict(
                    version=v,
                    company_id=cid,
                    wall_s=row["seconds"],
                    search_capture_s=row["events"][0]["seconds"],
                    fetch_in_run_s=sum(e["seconds"] for e in row["events"] if e["kind"] == "http"),
                    model_in_run_s=sum(e["seconds"] for e in calls),
                    actions=len(res["action_trace"]),
                )
            )
        t = load(folder / "timing.json")
        wall = (datetime.fromisoformat(t["end"]) - datetime.fromisoformat(t["start"])).total_seconds()
        stats[v] = dict(
            counts,
            wall=wall,
            per_minute=round(6000 / wall, 2),
            mean=st.mean(duration),
            p50=st.median(duration),
            p90=pct(duration, 0.9),
            p95=pct(duration, 0.95),
            model_name=t["model"],
        )
        costs.append(
            dict(
                version=v,
                price="unavailable",
                measured_tokens=counts["tokens"],
                measured_calls=counts["measured"],
                missing_calls=counts["calls"] - counts["measured"],
                cost=None,
                per_company=None,
                per_correct=None,
                per_verified_contact=None,
            )
        )
    for exp, scores in sorted(scenarios.items()):
        fields = [dict(experiment=exp, field=k, **metric(x[k] for x in scores if k in x)) for k in FIELDS]
        byfield.extend(fields)
        for cc in sorted(set(r["country"] for r in refs)):
            subset = [x for x, r in zip(scores, refs) if r["country"] == cc]
            bycountry.append(
                dict(
                    experiment=exp,
                    country=cc,
                    companies=len(subset),
                    **metric(v for x in subset for v in x.values()),
                )
            )
        presence = []
        for ref, row in zip(refs, scores):
            if not (ref.get("website") or ref.get("domain")):
                continue
            presence.append(
                evaluate(
                    "website",
                    ref.get("website") or ref["domain"],
                    (row.get("website") or row.get("domain") or {}).get("pred"),
                    ref["country"],
                )
            )
        matrix.append(
            dict(
                experiment=exp,
                **metric(v for x in scores for v in x.values()),
                macro_f1=st.mean(x["f1"] for x in fields if x["f1"] != None),
                macro_precision=st.mean(x["precision"] for x in fields if x["precision"] != None),
                macro_recall=st.mean(x["recall"] for x in fields if x["recall"] != None),
                **{"web_" + k: v for k, v in metric(presence).items()},
            )
        )
    diffs = []
    for i, (ref, b, a) in enumerate(zip(refs, runs["baseline"], runs["improved"])):
        cid = ids[i]
        x, y = b["result"], a["result"]

        def hit(letter):
            return {k for k, v in scenarios[letter][i].items() if v["match"]}

        def values(pred):
            return {k: v["value"] for k, v in pred["filled"].items()}

        lost = hit("A") - hit("B")
        gained = hit("B") - hit("A")
        failed = (
            any(e.get("error") for r in [a, b] for e in r["events"] if e["kind"] == "model")
            or a["panel_error"]
        )
        changed = [k for k in FIELDS if values(x).get(k) != values(y).get(k)]
        comparable = [k for k in changed if k in scenarios["A"][i]]
        eliminated = [k for k in comparable if k not in values(y) and k not in hit("A")]
        category = (
            "inconclusive_due_to_external_failure"
            if failed
            else "newly_missing"
            if x["filled"] and not y["filled"]
            else "newly_found"
            if y["filled"] and not x["filled"]
            else "regressed"
            if lost
            else "improved"
            if gained or eliminated
            else "evaluation_only_change"
            if hit("A") != hit("C") or hit("B") != hit("D")
            else "unchanged"
        )
        tier = x["new_level"] != y["verification"]["proposed_tier"]
        changed = [k for k in FIELDS if values(x).get(k) != values(y).get(k)]
        reason = (
            "provider error"
            if failed
            else "new contact extraction or different source ranking" if "phone" in changed
            else "changed model input, inspect changed evidence"
            if changed
            else "verification gate"
            if tier
            else "scoring rule"
            if category == "evaluation_only_change"
            else "no strict change"
        )
        item = dict(
            company_id=cid,
            company=ref["company_name"],
            country=ref["country"],
            diagnostic=cid in diagnostic,
            classification=category,
            lost="|".join(sorted(lost)),
            gained="|".join(sorted(gained)),
            changed="|".join(changed),
            **{letter: len(hit(letter)) for letter in "ABCD"},
            before_tier=x["new_level"],
            eligible=y["verification"]["proposed_tier"],
            identity=y["verification"]["identity_status"],
            reason=reason,
            action="inspect private evidence and corroborate independently"
            if changed or lost or tier or failed
            else "retain",
        )
        overview.append(item)
        diffs.append(
            dict(
                **item,
                before=values(x),
                after=values(y),
                reference={k: ref.get(k) for k in FIELDS},
                evidence=[x["filled"], y["filled"]],
                decision=y["verification"],
                scores={e: scenarios[e][i] for e in scenarios},
            )
        )
        traces.append(
            dict(
                **item,
                latencies=[b["seconds"], a["seconds"]],
                trace=[
                    [
                        dict(
                            action=z["action"],
                            reason=z["reason"],
                            added=z.get("added", []),
                            ms=z.get("duration_ms"),
                            ids=z.get("new_evidence_ids", []),
                        )
                        for z in row["action_trace"]
                    ]
                    for row in (x, y)
                ],
                evidence=[
                    [
                        dict(field=k, method=f["method"], domain=web(f["source_url"]))
                        for k, f in row["filled"].items()
                    ]
                    for row in (x, y)
                ],
            )
        )
    for filename, rows in (
        ("experiment_matrix", matrix),
        ("country_metrics", bycountry),
        ("field_metrics", byfield),
        ("company_comparison", overview),
        ("regression_analysis", overview),
        ("latency_breakdown", timing),
        ("token_usage", tokens),
        ("cost_analysis", costs),
    ):
        table(root, filename, rows)
    lines(root / "provider_errors.jsonl", errors)
    lines(root / "private_regression_details.jsonl", diffs)
    dump(root / "evaluator_v1_results.json", {k: scenarios[k] for k in "AB"})
    dump(root / "evaluator_v2_results.json", {k: scenarios[k] for k in "CD"})
    ci = {k: boot(scenarios[k[0]], scenarios[k[1]]) for k in ("AB", "CD", "AC", "BD")}
    replay = {}
    for v in versions:
        folder = root / "live" / v
        if (folder / "scores.json").exists():
            saved = [load(folder / f"{cid}.json") for cid in ids]
            times = [r["seconds"] for r in saved]
            live_timing=load(folder/"timing.json")
            live_seconds=(datetime.fromisoformat(live_timing["end"])-datetime.fromisoformat(live_timing["start"])).total_seconds()
            replay[v] = dict(live_wall=live_seconds,live_p90=pct(times,.9),
                             fresh_model_calls=sum(e["kind"]=="model" and not e["cached"] for r in saved for e in r["events"]),
                             fresh_http_actions=sum(e["kind"]=="http" and not e["cached"] for r in saved for e in r["events"]),
                gaps=sum(len(r["gaps"]) for r in saved),
                identical=sum(r["result"]["filled"] == s["result"]["filled"] for r, s in zip(saved, runs[v])),
                mean=st.mean(times),
                median=st.median(times),
                p95=pct(times, 0.95),
            )
    dump(
        root / "run_manifest.json",
        dict(
            source=manifest,
            workers=2,
            budget=dict(search=2 if "expanded" in root.name else 1, page=1, browser=0, social=False),
            seed=42,
            bootstrap=ci,
            stats=stats,
            diagnostics=sorted(diagnostic),
            live_acquisition=replay,
            final_replay_timing={v:load(root/"confirm"/v/"timing.json") for v in versions},
            start_end={v: load(root / "live" / v / "timing.json") for v in versions},
            hashes={
                str(f): digest(f)
                for f in [
                    ROOT / "inputs.json",
                    *sorted(Path("agents/enricher").rglob("*.py")),
                    *sorted(Path(__file__).parent.glob("*.py")),
                    *sorted((root/"tapes").glob("*/*.json")),
                    *sorted(Path("artifacts/enricher_benchmark/tapes/http").glob("*.json")),
                    *sorted((ROOT / "panel").glob("*.json")),
                    *root.glob("*predictions.jsonl"),
                ]
            },
            policy="One shared cold SearXNG panel. Identical public HTTP and completion requests memoized across arms. No hidden fields.",
        ),
    )
    data = dict(
        matrix=matrix,
        fields=byfield,
        countries=bycountry,
        stats=stats,
        companies=traces,
        ci=ci,
        audit=Counter(q["flags"] for q in qa if q["flags"]),
        replay=replay,
    )
    template = (Path(__file__).parent / "templates/dashboard.html").read_text("utf8")
    (root / "benchmark_dashboard.html").write_text(
        template.replace("__DATA__", json.dumps(data).replace("<", r"\u003c")), "utf8"
    )
    print(
        root, [(x["experiment"], x["matched"], x["predicted"], x["denominator"], x["f1"]) for x in matrix], ci
    )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
