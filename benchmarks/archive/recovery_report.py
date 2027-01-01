"""Score the evaluation recordings and produce a local dashboard."""

import csv
import json
import re
from collections import Counter
from pathlib import Path
from statistics import mean, median

from agents.enricher.evaluation.reference_fields import web
from agents.enricher.integrations.fetcher import extract_structured, PoliteFetcher
from agents.enricher.rules.identity import is_hit_relevant, score_name_similarity
from agents.enricher.rules.normalize import phone_candidates
from agents.enricher.rules.sources import is_official_candidate
from benchmarks.archive.freeze import ROOT, digest
from benchmarks.archive.recovery_audit import OUT, search_path
from benchmarks.archive.run import load, dump

IDENT = {"ACTIVE_AND_RELEVANT", "REDIRECTED_SAME_BUSINESS"}
OWN = OUT.parent / "website_ownership"


def write(name, rows):
    if not rows:
        return
    with (OUT / (name + ".csv")).open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, rows[0].keys())
        w.writeheader()
        w.writerows(rows)


def position(record, target):
    return next((i for i, h in enumerate(record["results"], 1) if web(h.get("url")) == target), 0)


def summarize(name, pairs, originals):
    ranks = [x["rank"] for x in pairs]
    hits = sum(bool(r) for r in ranks)
    calls = sum(x["queries"] for x in pairs)
    incremental = sum(bool(x["rank"]) and not originals[x["id"]] for x in pairs)
    samples = [v for x in pairs for v in x["seconds"]]
    available = sum(bool(x["queries"]) for x in pairs)
    return dict(
        strategy=name,
        evaluated=len(pairs),
        available=available,
        queries=calls,
        recovered_any_depth=hits,
        incremental_vs_original=incremental,
        incremental_per_query=incremental / calls if calls else None,
        queries_per_recovered=calls / hits if hits else None,
        **{f"hits_at_{k}": sum(0 < r <= k for r in ranks) for k in (1, 3, 5, 10, 20)},
        mrr=mean(1 / r if r else 0 for r in ranks),
        median_query_seconds=median(samples) if samples else None,
        queries_with_provider_errors=sum(x["errors"] for x in pairs),
        empty_error_queries=sum(x["empty_errors"] for x in pairs),
    )


def observation(cid, target, records):
    return dict(
        id=cid,
        rank=min((r for p in records if (r := position(p, target))), default=0),
        queries=len(records),
        seconds=[p["seconds"] for p in records],
        errors=sum(bool(p["errors"]) for p in records),
        empty_errors=sum(bool(p["errors"]) and not p["results"] for p in records),
    )


def forensic(rows):
    blocked = list(csv.DictReader((OWN / "blocked_19.csv").open(encoding="utf-8-sig")))
    identities, failures = [], []
    for row in blocked:
        if row["arm"] != "D" or row["classification"] not in {"Identity rejected", "Fetch failed"}:
            continue
        cid = int(row["company_id"])
        raw = load(OWN / "P5/live/improved" / f"{cid}.json")
        event = [e for e in raw["events"] if e["kind"] == "http"][int(row["visit_order"]) - 1]
        cache = OWN / "tapes/http" / (event["key"] + ".json")
        if not cache.exists():
            cache = OUT.parent / "enricher_benchmark/tapes/http" / cache.name
        page = load(cache)
        url = page["final_url"]
        check = next(
            (
                u["decision"]
                for u in raw["result"]["url_records"]
                if "decision" in u and u["resolved_url"] == url
            ),
            {},
        )
        if row["classification"] == "Fetch failed":
            err = page.get("error") or ""
            status = page.get("status")
            technical = (
                "Robots gate denied or unavailable"
                if "robots" in err
                else "HTTP " + str(status)
                if status in (403, 429)
                else "Read timeout"
                if "read timed out" in err.casefold()
                else "DNS or connection failure"
                if "ConnectionError" in err
                else err
            )
            policy_file = OUT / "robots" / f"{cid}.json"
            policy = load(policy_file) if policy_file.exists() else {}
            if "CERTIFICATE_VERIFY_FAILED" in policy.get("error", ""):
                technical = "Robots gate stop. Follow-up robots.txt probe failed TLS certificate validation."
            failures.append(
                dict(
                    company_id=cid,
                    name=row["company"],
                    reference=row["domain"],
                    status=status,
                    error=err,
                    technical_reason=technical,
                    policy_followup=policy,
                    repeatability=(
                        "Reference root accessible. Exact blocked path not retried."
                        if status == 403 and rows[cid]["status"] in IDENT
                        else "Robots/access restriction also affected the reference probe. Exact path not retried."
                        if rows[cid]["status"] == "ACCESS_RESTRICTED" and ("robots" in err or status == 403)
                        else "Inconclusive without same-URL independent repeat"
                    ),
                    health_status=rows[cid]["status"],
                    redirects=page.get("chain"),
                    recording=str(cache),
                )
            )
            continue
        html = page["html"]
        meta, org, _ = extract_structured(html, url, rows[cid]["country"])
        parsed = PoliteFetcher._parse(url, url, html, rows[cid]["country"])
        email_domains = sorted(set(re.findall(r"@[a-z0-9.-]+\.[a-z]{2,}", html.casefold())))
        socials = sorted(
            set(re.findall(r"https?://(?:www\.)?(?:facebook|instagram|linkedin)\.com/[^\s<>\"']+", html))
        )[:12]
        reasons = []
        if not check.get("ownership"):
            reasons.append("missing independent ownership hint")
        if check.get("score", 0) < 0.82:
            reasons.append("below 0.82 threshold")
        for key in ("branch_conflict", "name_conflict", "parked"):
            if check.get(key):
                reasons.append(key)
        identities.append(
            dict(
                company_id=cid,
                name=row["company"],
                reference=row["domain"],
                url=url,
                organization=org.get("company_name"),
                name_similarity=score_name_similarity(row["company"], org.get("company_name", "")),
                domain_similarity=score_name_similarity(row["company"], web(url).split(".")[0]),
                city=org.get("city"),
                address=org.get("address"),
                metadata={k: meta[k] for k in ("title", "description", "og:title", "canonical") if k in meta},
                email_domains=email_domains[:16],
                structured_phone=org.get("phone"),
                visible_phone_candidates=list(
                    dict.fromkeys(phone_candidates(parsed.text, rows[cid]["country"]))
                )[:10],
                social_links=socials,
                score=check.get("score"),
                ownership=check.get("ownership"),
                signals=check.get("signals"),
                rejection="; ".join(reasons),
                branch_conflict=check.get("branch_conflict"),
                health_status=rows[cid]["status"],
                corroboration="On-page claims share one first-party source. The acceptance trace contains no qualifying ownership hint.",
                recording=str(cache),
            )
        )
    assert len(identities) == 10 and len(failures) == 6
    return identities, failures


def main():
    diag = load(OUT.parent / "website_diagnostics/dashboard_data.json")
    companies = diag["companies"]
    refs = {r["company_id"]: r for r in companies}
    health = {cid: load(OUT / "health" / f"{cid}.json") for cid in refs}
    redirect_review = []
    for cid, health_row in health.items():
        for probe in health_row["probes"]:
            host = probe["registered_domain"]
            if host and host != refs[cid]["reference_domain"]:
                redirect_review.append(dict(company_id=cid, reference=refs[cid]["reference_domain"],
                    destination=host, destination_status=probe["status"],
                    review=("questionable reference destination" if host == "hugedomains.com" or
                            "casino" in host.split(".")[0] else "cross-domain redirect requires ownership confirmation"),
                    redirect_chain=probe["chain"]))
    manifest = load(OUT / "query_manifest.json")
    original = {cid: r["original_search_rank"] or 0 for cid, r in refs.items()}
    strategy = {k: [] for k in "ABCDEFGHI"}
    budget = {k: [] for k in range(1, 6)}
    details = []
    for cid, row in refs.items():
        q = manifest[str(cid)]
        target = row["reference_domain"]
        captures = {k: load(search_path(v)) for k, v in q.items() if search_path(v).exists()}
        original_capture = load(ROOT / "panel" / f"{cid}.json")
        for k, v in q.items():
            if v == original_capture["q"]:
                captures[k] = dict(original_capture, source="original_panel")
        for k in strategy:
            obs = observation(cid, target, [captures[k]] if k in captures else [])
            strategy[k].append(obs)
        # Use fixed diversity and stop only when independently issued queries agree
        # on the first relevant domain. Reference labels never influence that rule.
        seen, votes, positions, requests_used = set(), Counter(), [], []
        stopped = False
        ceiling = 0
        for k in ("F", "A", "G", "B", "D", "I", "E", "H", "C"):
            if k not in captures or q[k] in seen:
                continue
            seen.add(q[k])
            if len(seen) > 5:
                break
            p = captures[k]
            if position(p, target):
                ceiling = len(seen) if not ceiling else ceiling
            if stopped:
                continue
            positions.append(p)
            requests_used.append(k)
            first = next(
                (
                    web(h.get("url"))
                    for h in p["results"][:5]
                    if web(h.get("url"))
                    and is_hit_relevant(row["company_name"], h.get("title") or "", h.get("content") or "")
                ),
                None,
            )
            if first:
                votes[first] += 1
            stopped = bool(first and votes[first] >= 2)
        for k in budget:
            budget[k].append(observation(cid, target, positions[:k]))
        observed = [k for k, p in captures.items() if position(p, target)]
        details.append(
            dict(
                company_id=cid,
                name=row["company_name"],
                country=row["country"],
                reference=target,
                health=health[cid]["status"],
                original_rank=original[cid],
                retrieved_by=observed,
                available_strategies=list(captures),
                diverse_requests=requests_used,
                diverse_first_discovery_without_stop=ceiling,
                diverse_rank=budget[5][-1]["rank"],
                nominated=row["entered"],
                selected=row["selected_for_visit"],
                fetched=row["fetched"],
                accepted=row["success"],
                first_loss=("recovered" if row["success"] else row["primary_failure_stage"]),
            )
        )
    stats = [summarize(k, rows, original) for k, rows in strategy.items()]
    growth = [summarize("J@" + str(k), rows, original) for k, rows in budget.items()]
    for i, row in enumerate(growth):
        previous = growth[i - 1] if i else {"recovered_any_depth": 0, "queries": 0}
        row["new_references_at_budget"] = row["recovered_any_depth"] - previous["recovered_any_depth"]
        row["incremental_queries"] = row["queries"] - previous["queries"]
        row["new_references_per_incremental_query"] = (
            row["new_references_at_budget"] / row["incremental_queries"]
            if row["incremental_queries"]
            else None
        )
    engine = []
    panels = {cid: load(ROOT / "panel" / f"{cid}.json") for cid in refs}
    for name in ("bing", "yahoo", "brave"):
        attributed = lambda p: [
            (i, h) for i, h in enumerate(p["results"], 1) if name in (h.get("engines") or [h.get("engine")])
        ]
        engine.append(
            dict(
                engine=name,
                query_contributions=sum(bool(attributed(p)) for p in panels.values()),
                reported_failures=sum(any(e[0] == name for e in p["errors"]) for p in panels.values()),
                mean_attributed_results=mean(len(attributed(p)) for p in panels.values()),
                unique_attributed_domains=len(
                    {web(h["url"]) for p in panels.values() for _, h in attributed(p)} - {""}
                ),
                unique_official_eligible_domains=len(
                    {
                        web(h["url"])
                        for p in panels.values()
                        for _, h in attributed(p)
                        if is_official_candidate(h.get("url") or "") and web(h["url"])
                    }
                ),
                reference_companies_any_rank=sum(
                    any(web(h["url"]) == refs[cid]["reference_domain"] for _, h in attributed(p))
                    for cid, p in panels.items()
                ),
                **{
                    f"aggregate_slot_hits_at_{k}": sum(
                        any(
                            i <= k and web(h["url"]) == refs[cid]["reference_domain"]
                            for i, h in attributed(p)
                        )
                        for cid, p in panels.items()
                    )
                    for k in (5, 10, 20)
                },
                native_rank=None,
                native_latency_seconds=None,
            )
        )
    identities, failures = forensic(health)
    for identity in identities:
        cid = identity["company_id"]
        domain = identity["reference"]
        hints = {}
        for query in set(manifest[str(cid)].values()):
            path = search_path(query)
            if not path.exists():
                continue
            for hit in load(path)["results"]:
                source = web(hit["url"])
                if (
                    source
                    and source != domain
                    and domain in (hit.get("content") or "").casefold()
                    and is_hit_relevant(identity["name"], hit.get("title") or "", hit.get("content") or "")
                ):
                    hints[source] = hit["url"]
        identity["third_party_snippet_mentions_for_review"] = sorted(hints)
    valid = {cid for cid, r in health.items() if r["status"] in IDENT}
    city_supported = {
        cid for cid in valid if any(p["status"] == 200 and p["city_mentioned"] for p in health[cid]["probes"])
    }
    accessible = {
        cid for cid, r in health.items() if any(p["status"] == 200 and not p["error"] for p in r["probes"])
    }
    summary = dict(
        companies=55,
        health_counts=dict(Counter(r["status"] for r in health.values())),
        accessible=len(accessible),
        validated=len(valid),
        validated_recovered=sum(refs[cid]["success"] for cid in valid),
        name_and_city_supported=len(city_supported),
        name_and_city_recovered=sum(refs[cid]["success"] for cid in city_supported),
        original_retrieved=sum(bool(v) for v in original.values()),
        original_retrieved_accessible=sum(bool(original[cid]) for cid in accessible),
        original_retrieved_validated=sum(bool(original[cid]) for cid in valid),
        any_query_retrieved=sum(bool(r["retrieved_by"]) for r in details),
        any_query_validated=sum(bool(r["retrieved_by"]) and r["company_id"] in valid for r in details),
        nominated=sum(r["nominated"] for r in details),
        selected=sum(r["selected"] for r in details),
        fetched=sum(r["fetched"] for r in details),
        accepted=sum(r["accepted"] for r in details),
        distinct_live_queries=sum(load(p)["source"] == "live" for p in (OUT / "search").glob("*.json")),
    )
    summary["validated_misses_by_stage"] = dict(
        Counter(r["first_loss"] for r in details if r["company_id"] in valid and not r["accepted"])
    )
    summary["newly_retrieved_accessible"] = sum(
        bool(r["retrieved_by"]) and not r["original_rank"] and r["company_id"] in accessible for r in details
    )
    summary["newly_retrieved_validated"] = sum(
        bool(r["retrieved_by"]) and not r["original_rank"] and r["company_id"] in valid for r in details
    )
    summary["distinct_reference_health_redirects"] = sum(
        any(len(p["chain"]) > 1 for p in r["probes"]) for r in health.values()
    )
    summary["possible_js_shells_on_accessible_response"] = sum(
        any(p["possible_js_shell"] and p["status"] == 200 and not p["error"] for p in r["probes"])
        for r in health.values()
    )
    live = [load(p) for p in (OUT / "search").glob("*.json")]
    live = [r for r in live if r["source"] == "live"]
    fresh_by_query = {r["q"]: r for r in live}
    for row in engine:
        name = row["engine"]
        live_counts = [
            sum(name in (h.get("engines") or [h.get("engine")]) for h in p["results"]) for p in live
        ]
        row.update(
            tested_live_queries=len(live),
            live_queries_with_contribution=sum(bool(n) for n in live_counts),
            live_reported_failures=sum(any(e[0] == name for e in p["errors"]) for p in live),
            live_mean_attributed_results=mean(live_counts) if live_counts else None,
            live_reference_companies=sum(
                any(
                    web(h.get("url")) == r["reference_domain"]
                    and name in (h.get("engines") or [h.get("engine")])
                    for q in set(manifest[str(cid)].values())
                    for h in fresh_by_query.get(q, {}).get("results", [])
                )
                for cid, r in refs.items()
            ),
        )
    summary["live_reported_engine_errors"] = dict(
        Counter((e[0] + ": " + e[1]) for r in live for e in r["errors"])
    )
    summary["reference_health_note"] = (
        "Identity-consistent public content, independently probed. This does not establish legal ownership."
    )
    summary["captured_strategy_cells"] = sum(r["available"] for r in stats)
    summary["planned_strategy_cells"] = sum(len(v) for v in manifest.values())
    dump(
        OUT / "run_manifest.json",
        {
            "original_dataset": load(ROOT / "dataset_hashes.json"),
            "audited_company_ids": list(refs),
            "scoring": "Registered-domain match, no model, score after capture",
            "search_page": 1,
            "pacing_seconds_between_starts": 2,
            "reference_probes_are_evaluation_only": True,
            "masked_input_sha256": digest(ROOT / "inputs.json"),
            "query_manifest_sha256": digest(OUT / "query_manifest.json"),
            "search_capture_count": len(list((OUT / "search").glob("*.json"))),
            "search_config_sha256": digest(OUT / "search_config.json"),
        },
    )
    for key, rows in (
        ("health", list(health.values())),
        ("search_strategies", stats),
        ("query_budget", growth),
        ("engines", engine),
        ("company_waterfall", details),
        ("identity_rejections", identities),
        ("fetch_failures", failures),
        ("redirect_review", redirect_review),
    ):
        cols = list(dict.fromkeys(k for row in rows for k in row))
        write(key, [{k: r.get(k) for k in cols} for r in rows])
    dump(OUT / "summary.json", summary)
    payload = dict(
        summary=summary,
        strategies=stats,
        budget=growth,
        engine=engine,
        companies=details,
        health=list(health.values()),
        identity=identities,
        fetch=failures,
        redirects=redirect_review,
    )
    template = (Path(__file__).parent / "templates/recovery_dashboard.html").read_text("utf8")
    (OUT / "diagnostic_dashboard.html").write_text(
        template.replace("__DATA__", json.dumps(payload).replace("<", r"\u003c")), "utf8"
    )
    previous_dashboard = OUT.parent / "website_diagnostics/diagnostic_dashboard.html"
    if previous_dashboard.exists():
        old = previous_dashboard.read_text("utf8")
        link = '<p><a href="../recovery_audit/diagnostic_dashboard.html">Open the website health and retrieval audit</a></p>'
        if link not in old:
            previous_dashboard.write_text(old.replace("<h1>", link + "<h1>", 1), "utf8")
    best = max(stats, key=lambda r: (r["hits_at_20"], r["available"]))
    incremental = max(stats, key=lambda r: r["incremental_vs_original"])
    report = [
        "# Gold 100 website recovery audit",
        "",
        f"The original SearXNG panel retrieved {summary['original_retrieved']}/55 reference domains. "
        f"{summary['original_retrieved_accessible']} of those were accessible in the new direct audit, and "
        f"{summary['original_retrieved_validated']} had independently observed identity-consistent content. "
        "These are measured overlapping ceilings. Restricted and inconclusive sites can raise the attainable number, but that has not been verified.",
        "",
        f"The standalone benchmark recorded {summary['captured_strategy_cells']}/{summary['planned_strategy_cells']} applicable "
        f"company-strategy cells and {summary['distinct_live_queries']} distinct fresh requests. "
        f"Across recorded strategies, {summary['any_query_retrieved']} distinct references appeared at any saved rank, "
        f"including {summary['any_query_validated']} from the identity-consistent subset.",
        "",
        "| Ceiling or observed outcome | Companies |",
        "|---|---:|",
        f"| Accessible reference response | {summary['accessible']}/55 |",
        f"| Identity-consistent content | {summary['validated']}/55 |",
        f"| Original raw retrieval | {summary['original_retrieved']}/55 |",
        f"| Best single observed strategy at 20 | {best['hits_at_20']}/55 ({best['strategy']}) |",
        f"| Any measured query, any available rank | {summary['any_query_retrieved']}/55 |",
        f"| Nominated in original run | {summary['nominated']}/55 |",
        f"| Selected in original run | {summary['selected']}/55 |",
        f"| Fetched in original run | {summary['fetched']}/55 |",
        f"| Verified and returned | {summary['accepted']}/55 |",
        "",
        f"Observed strict recall on the identity-consistent subset was {summary['validated_recovered']}/{summary['validated']}. "
        "This subset was selected by direct-probe availability and evidence and is not representative of the full manifest.",
        f"Within that subset, {summary['name_and_city_supported']} public sites also mentioned the input city, "
        f"and {summary['name_and_city_recovered']} of those were recovered. The remaining two have matching organization "
        "names, lack direct city confirmation, and raised branch conflicts on the historical candidate paths.",
        "",
        "## Reference health",
        "",
        *[f"- {k}: {v}" for k, v in summary["health_counts"].items()],
        "",
        "DNS failures are observations at probe time. The robots gate can stop after an explicit rule, an inaccessible robots file, "
        "or a request error. These records do not prove that 30 websites are down. Protocol probing stopped after an access denial "
        "rather than switching protocols to obtain the same restricted resource. Browser execution was disabled; short script-heavy "
        f"responses are possible JS shells ({summary['possible_js_shells_on_accessible_response']} observed), "
        "not confirmed JavaScript requirements. "
        f"The fetcher recorded a redirect chain for {summary['distinct_reference_health_redirects']} references. "
        f"{len(redirect_review)} crossed registered domains. "
        f"{sum(r['review']=='questionable reference destination' for r in redirect_review)} "
        "have questionable destinations, a casino-named site and a marketplace-named domain. "
        "Destination access restrictions prevented content verification. The other cross-domain redirects "
        "remain unverified. The audit did not establish a stale reference conclusively.",
        "",
        "## Retrieval",
        "",
        "A is name only, B name plus country, C name plus city and country, D exact quoted name, E normalized name, "
        "F name plus official website, G Arabic name or mechanical Arabic form with market, H mechanical English variant when "
        "available, and I the original saved query. J replays a diverse order and stops when two different query strings agree "
        "on the first relevant domain in their top five. J does not consult labels before stopping. "
        "Its Recall@K uses the best rank in any individual response observed within the budget. This is not a fused-list rank.",
        "",
        "| Strategy | Applicable responses | Recall@1 | @3 | @5 | @10 | @20 | MRR | New vs I |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        *[
            f"| {x['strategy']} | {x['available']}/55 | {x['hits_at_1']} | {x['hits_at_3']} | {x['hits_at_5']} | "
            f"{x['hits_at_10']} | {x['hits_at_20']} | {x['mrr']:.3f} | {x['incremental_vs_original']} |"
            for x in stats + growth
        ],
        "",
        f"The largest individual increment beyond the original retrieval was {incremental['incremental_vs_original']} references "
        f"for strategy {incremental['strategy']}. Counts use the original order and a fixed denominator of 55. "
        "Variants that share the same query share the same response. The panel used the frozen company order "
        "and was not randomized. Current results and historical responses were not recaptured simultaneously. "
        "Differences between live variants and the original panel include provider availability and index drift.",
        "",
        "## SearXNG and evidence limits",
        "",
        "Runtime config enabled Bing, Yahoo and Brave. DuckDuckGo, Qwant, Mojeek and Google were excluded from the active allowlist. "
        "The engine timeout was six seconds. Locale and geography came from the query text and the service defaults. "
        "The runner used page one; it did not probe pagination. Runtime advertised paging for Yahoo and Brave, and no paging for Bing. "
        "The result array is SearXNG's merged output. Engine attribution uses the engines array when present and the primary engine "
        "otherwise. The engine CSV therefore reports attributed aggregate slots. Historical engine-native rank and latency were unavailable. "
        "A query with no contribution and no engine error cannot be classified as a provider success or failure.",
        "",
        "## Ownership and fetch adjudication",
        "",
        "All ten rejected reference pages lacked a qualifying independent ownership hint. Three reached 0.82, seven fell below it, "
        "and two of those seven raised branch conflicts. Structured names, emails, phone candidates, address and social links in the "
        "CSV are first-party observations. A corporate domain or linked profile is a corroboration lead, not confirmation by itself. "
        "For the six failed visits, the saved path evidence showed three HTTP 403 responses, two robots-gate refusals, and one "
        "read timeout. Both follow-up robots.txt probes failed TLS certificate validation with an untrusted issuer chain in this client. "
        "The original capture did not retain the policy fetch error, so the TLS finding explains the repeat observation. "
        "GAC's reference root was accessible even though the Kuwait moving page returned 403. "
        "The other denied paths were not retried to bypass access restrictions.",
        "",
        "## Next experiment priorities",
        "",
        "| Priority | Evidence | Incremental cost and risk |",
        "|---|---|---|",
        "| Independent ownership evidence | Five misses on identity-consistent sites stopped at the ownership gate. "
        "Three fetched reference pages reached 0.82 and still lacked an ownership hint | One bounded public cross-check per tested case "
        "and zero model tokens initially. Medium effort and material precision risk if provenance is confused. |",
        f"| One additional deterministic query | Strategy {incremental['strategy']} found {incremental['incremental_vs_original']} "
        "reference domains absent from the original results | One search per selected company, zero model tokens, low implementation "
        "effort. Validate on a paired panel before changing defaults. |",
        "| Provider availability and coverage | Original Brave suspension affected 55 queries. "
        "Recoverable opportunity is unknown because its omitted responses are unobserved | Use service diagnostics and a paced paired test. "
        "Zero model costs. Medium effort and moderate sampling risk. |",
        "| Reference review and fetch diagnostics | 30 access-gated and six DNS-unresolved references need review. "
        "Two historical robots-gate failures repeated as TLS errors on policy files | Start with existing recordings and no additional "
        "model or search calls. Low engineering effort, medium manual effort. Preserve restrictions and references. |",
        "| Ranking | 19 originally unvisited references lacked an ownership hint. Additional visits under the existing acceptance policy recovered zero "
        "websites | Reorder only if a better eligibility signal is measured. Offline comparison costs zero HTTP, search, or model calls. "
        "Low effort but potential false associations if ranking is used as proof. |",
        "| Structured extraction and identity review | Seven of ten fetched reference rejections scored below 0.82, including two branch conflicts. "
        "No independently verified extraction-only recovery | Inspect saved HTML and annotate branch and attribution cues first. Zero extra requests "
        "or tokens for replay. Medium effort and high precision risk for unchecked branch matching. |",
        "",
        "No production settings or behavior changed. To reproduce, run `python -m benchmarks.archive.recovery_audit health`, "
        "`python -m benchmarks.archive.recovery_audit search`, `python -m benchmarks.archive.recovery_audit robots`, "
        "then `python -m benchmarks.archive.recovery_report`.",
    ]
    (OUT / "diagnostic_report.md").write_text("\n".join(report), "utf8")
    print(json.dumps(dict(summary=summary, strategies=stats, budget=growth, engine=engine), indent=2))


if __name__ == "__main__":
    main()
