"""Read-only reconstruction of the Gold 100 website funnel."""
import csv
import json
from collections import Counter
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import unquote, urlsplit

from benchmarks.archive.freeze import ROOT
from benchmarks.archive.run import load, dump
from agents.enricher.evaluation.reference_fields import web
from agents.enricher.integrations.search import SearxngSearchTool
from agents.enricher.rules.identity import is_hit_relevant, score_name_similarity
from agents.enricher.rules.sources import is_official_candidate
from agents.enricher.rules.urls import resolve
from agents.enricher.workflow.adaptive import AdaptivePipeline
from agents.enricher.workflow.context import CompanyContext
from agents.enricher.workflow.planner import next_action
from shared.schemas.enrichment_schemas import EnrichmentJob

OUT = Path("artifacts/website_diagnostics")
MODEL = Path("artifacts/enricher_benchmark_model/confirm/improved")
EXP = Path("artifacts/enricher_benchmark_expanded")
HTTP = Path("artifacts/enricher_benchmark/tapes/http")
ORDER = ("known domain", "social link", "email domain", "brand domain")


def csv_file(name, rows, fields=None):
    with (OUT / (name + ".csv")).open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fields or list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def pretty(n, d):
    return f"{n/d:.2%}" if d else "—"


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    refs = load(ROOT / "gold_100.json")
    scores = {x["company_id"]: x for x in load(MODEL / "scores.json")}
    jobs = {x["company_id"]: x for x in load(ROOT / "inputs.json")}
    rows, candidates, unresolved, decisions = [], [], [], []
    for ref in refs:
        if not ref.get("website"):
            continue
        cid = ref["company_id"]
        fn = f"{cid}.json"
        panel = load(ROOT / "panel" / fn)
        saved = load(MODEL / fn)
        result = saved["result"]
        target = web(ref["website"])
        raw = panel["results"]
        job = EnrichmentJob(**jobs[cid])
        ctx = CompanyContext(job)
        search = SearxngSearchTool(pause_seconds=0)
        search.http.get = Mock()
        search.http.get.return_value.json.return_value = {
            "results": raw, "unresponsive_engines": panel["errors"]
        }
        # Execute the actual first-search handling with only blinded input.
        AdaptivePipeline._search(type("Replay", (), {"search_tool": search})(), ctx, panel["q"])
        expected = next_action(ctx, 1, 1, True)
        ordered = sorted(
            ((ctx.ownership_hint(url), url) for url in ctx.sites if ctx.ownership_hint(url)),
            key=lambda item: ORDER.index(item[0]),
        )
        ranked = [url for _, url in ordered]
        rank = next((i for i, url in enumerate(ranked, 1) if web(url) == target), None)
        direct, snippet, filtered, redirects, unresolved_target, titles = [], [], [], [], [], []
        for i, hit in enumerate(raw, 1):
            url = hit["url"] or ""
            info = resolve(url, provider=hit.get("engine") or "")
            match = info.registered_domain == target
            literal = target in unquote(unquote(url)).casefold()
            if match:
                direct.append(i)
                if len(info.redirect_chain) > 1:
                    redirects.append(i)
            if literal and not match and not info.resolved_url:
                unresolved_target.append(i)
            title, content = hit.get("title") or "", hit.get("content") or ""
            if target in content.casefold():
                snippet.append(i)
            if target in title.casefold():
                titles.append(i)
            relevant = is_hit_relevant(job.company_name, title, content)
            official = bool(info.canonical_url and is_official_candidate(info.canonical_url))
            if match and relevant and official:
                filtered.append(i)
            if not info.resolved_url:
                unresolved.append(dict(company_id=cid, rank=i, provider=hit.get("engine"),
                    raw_url=info.raw_url, reference_literal=literal))
            candidates.append(dict(company_id=cid, raw_rank=i, engine=hit.get("engine"), domain=info.registered_domain,
                reference=match, title_similarity=round(score_name_similarity(job.company_name, title.split("|")[0]), 2),
                relevant=relevant, official=official, entered=info.canonical_url in ctx.sites,
                ownership=ctx.ownership_hint(info.canonical_url), rank=(ranked.index(info.canonical_url)+1
                    if info.canonical_url in ranked else None), usable_url=info.canonical_url))
        visits = [a["target"] for a in result["action_trace"] if a["action"] in ("visit", "contact_page")]
        http = [load(HTTP / (e["key"] + ".json")) for e in saved["events"] if e["kind"] == "http"]
        selected = any(web(u) == target for u in visits) or any(web(h.get("final_url")) == target for h in http)
        page = next((h for h, u in zip(http, visits) if target in (web(u), web(h.get("final_url")))), None)
        fetched = bool(page and page.get("status") == 200 and page.get("html") and not page.get("error"))
        checks = [dict(company_id=cid, url=u["resolved_url"], **u["decision"])
                  for u in result["url_records"] if "decision" in u]
        decisions.extend(checks)
        identity = next((u for u in checks if web(u["url"]) == target), None)
        entered = any(web(u) == target for u in ctx.sites)
        passed = bool(filtered or entered)
        prediction = scores[cid]["field_scores"]["website"]
        success = prediction["match"]
        reason, detail = "", ""
        if not success:
            if not raw and panel["errors"]:
                reason, detail = "SEARCH_PROVIDER_FAILURE", "Recorded search failed with no results."
            elif not direct and not entered and not selected:
                if unresolved_target:
                    reason, detail = "REDIRECT_RESOLUTION_FAILURE", "Reference literal exists inside an unresolved URL."
                else:
                    reason, detail = "NOT_PRESENT_IN_SEARCH_RESULTS", "No resolvable result URL or offered site on the reference domain."
            elif not passed and not selected:
                reason, detail = "INCORRECT_FILTERING", "Reference-domain results failed is_hit_relevant on title and snippet. Official-site eligibility passed."
            elif not selected and not rank:
                reason, detail = "PLANNER_DECISION_FAILURE", "Reference entered the site list without any ownership hint, so the planner did not schedule it."
            elif not selected and rank and visits and expected and expected.target == visits[0]:
                if result["verification"]["website_verified"]:
                    reason, detail = "EARLY_STOPPING", "Earlier candidate verified. An accepted site suppresses further candidate visits even with a larger budget."
                else:
                    reason, detail = "VISIT_BUDGET_EXHAUSTED", "An earlier eligible candidate consumed the single recorded visit."
            elif page and not fetched:
                err = page.get("error") or ""
                reason = "ACCESS_RESTRICTED" if page.get("blocked") else "DNS_FAILURE" if "DNS" in err else "HTTP_FETCH_FAILURE"
                detail = f"Recorded fetch status {page.get('status')} and error {err}."
            elif identity and identity["decision"] == "rejected":
                reason, detail = "IDENTITY_FALSE_NEGATIVE", "Reference-domain candidate rejected by identity rules. Reference ownership remains unaudited."
            elif identity and identity["decision"] == "verified" and web(prediction["pred"]) == target:
                reason, detail = "EVALUATOR_MISMATCH", "Returned registered domain matches the reference but exact host-level V1 grading disagrees."
            else:
                reason, detail = "INSUFFICIENT_TRACE_DATA", "Saved actions do not establish the decisive failure."
        follow = load(EXP / "confirm/improved" / fn)
        second = [load(EXP / "tapes/search2" / (e["key"] + ".json"))
                  for e in follow["events"] if e["kind"] == "search2"]
        expansion = [i for rec in second for i, h in enumerate(rec.get("results", []), 1) if web(h.get("url")) == target]
        rows.append(dict(company_id=cid, company_name=job.company_name, country=job.country, city=job.city,
            reference_domain=target, queries_generated=None, queries_executed=result["queries_used"],
            raw_results_count=len(raw), reference_found_in_search=bool(direct), original_search_rank=min(direct, default=None),
            reference_found_in_snippet=bool(snippet), title_ranks=titles, snippet_ranks=snippet,
            url_normalization_status="resolved" if direct else "unresolved literal" if unresolved_target else "no matching URL",
            wrapper_ranks=redirects, passed_filtering=passed,
            filter_rejection_reason=detail if reason=="INCORRECT_FILTERING" else None, candidate_score=None,
            candidate_rank=rank, entered=entered, selected_for_visit=selected, selected_domain=web(visits[0]) if visits else None,
            fetch_status=({k:v for k,v in page.items() if k!="html"} if page else None), fetched=fetched,
            identity_confidence=identity["score"] if identity else None, identity_evidence=identity["signals"] if identity else [],
            identity_rejection_reason=identity if identity and identity["decision"]=="rejected" else None,
            verified=bool(identity and identity["decision"]=="verified"), final_prediction=prediction["pred"],
            returned=web(prediction["pred"])==target, success=success, primary_failure_stage=reason,
            primary_failure_reason=detail, secondary_factors=panel["errors"], diagnostic_confidence="bounded" if reason else "measured",
            two_query_reference_ranks=expansion, two_query_prediction=follow["result"]["filled"].get("website",{}).get("value"),
            supporting_evidence=[str(ROOT/"panel"/fn), str(MODEL/fn), *[str(HTTP/(e["key"]+".json"))
                for e in saved["events"] if e["kind"]=="http"]], actions=[{k:a.get(k) for k in ("action","target","reason")} for a in result["action_trace"]],
            eligible_candidate_domains=[web(u) for u in ranked], reference_raw_ranks=direct,
            engine_counts=dict(Counter(h.get("engine") for h in raw))))
    assert len(rows)==55 and sum(r["success"] for r in rows)==6
    misses=[r for r in rows if not r["success"]]
    keys=("company_id","company_name","country","reference_domain","original_search_rank","candidate_rank",
          "selected_domain","final_prediction","primary_failure_stage","primary_failure_reason")
    for name, group in (("missed_49_websites", misses), ("successful_6_websites", [r for r in rows if r["success"]])):
        csv_file(name, [{k:r[k] for k in keys} for r in group])
    (OUT/"company_diagnostics.jsonl").write_text("".join(json.dumps(r,ensure_ascii=False)+"\n" for r in rows),"utf8")
    csv_file("candidate_ranking_analysis", candidates)
    csv_file("identity_rejections", [d for d in decisions if d["decision"]=="rejected"], list(decisions[0]))
    csv_file("malformed_urls", unresolved, ["company_id","rank","provider","raw_url","reference_literal"])
    failure=[dict(reason=k,count=n,miss_pct=pretty(n,49),eligible_pct=pretty(n,55),
                  evidence="See company_diagnostics.jsonl") for k,n in Counter(r["primary_failure_stage"] for r in misses).most_common()]
    csv_file("failure_distribution", failure)
    funnel=[]
    remaining=rows
    for label, test in [
        ("Eligible",lambda r: True),("Search returned rows",lambda r:r["raw_results_count"]),
        ("Reference found in raw URLs",lambda r:r["reference_found_in_search"]),
        ("Normalized reference",lambda r:r["url_normalization_status"]=="resolved"),
        ("Survived filters",lambda r:r["passed_filtering"]),("Entered ranking",lambda r:r["entered"]),
        ("Selected",lambda r:r["selected_for_visit"]),("Fetched",lambda r:r["fetched"]),
        ("Verified",lambda r:r["verified"]),("Returned",lambda r:r["returned"]),
        ("Correctly evaluated",lambda r:r["success"])]:
        before=len(remaining)
        remaining=[r for r in remaining if test(r)]
        n=len(remaining)
        funnel.append(dict(stage=label,remaining=n,lost=before-n,conversion=pretty(n,before),recall=pretty(n,55)))
    csv_file("website_funnel", funnel)
    counters=[]
    def add(metric,count,note):
        counters.append(dict(metric=metric,count=count,note=note))
    for k in (1,3,5,10,20):
        add(f"Search Recall@{k}",sum(0<(r["original_search_rank"] or 0)<=k for r in rows), "Divide by 55. Saved SearXNG aggregate order.")
        add(f"Candidate Recall@{k}",sum(0<(r["candidate_rank"] or 0)<=k for r in rows),"Divide by 55. Ownership-priority order after first search.")
    add("Search MRR",sum(1/r["original_search_rank"] for r in rows if r["original_search_rank"])/55,"Zero for absent references.")
    add("Retrieved but unvisited misses",sum(r["reference_found_in_search"] and not r["selected_for_visit"] for r in misses),"Observed")
    for k in (3,5):
        add(f"Additional initially ranked reference within {k}",sum(0<(r["candidate_rank"] or 0)<=k and not r["selected_for_visit"] for r in misses),"Static upper bound. Planner independently caps candidate visits at two and identity can end exploration.")
    add("Additional first-search candidate visits under perfect ranking",sum(bool(r["candidate_rank"]) and not r["selected_for_visit"] for r in misses),"Upper bound on additional visits. Fetch and verification outcomes are unknown.")
    add("Initial offered-site ceiling",sum(r["entered"] for r in rows),"Upper bound before ownership gating.")
    add("Additional visit under budget increase alone",sum(r["primary_failure_stage"]=="VISIT_BUDGET_EXHAUSTED" for r in misses),"The only lower-ranked reference was behind an accepted site. The planner stops alternative visits once ownership is accepted.")
    add("Search result URL ceiling",sum(r["reference_found_in_search"] for r in rows),"Perfect use of saved result destinations. Does not establish identity.")
    add("Retrieved or offered ceiling",sum(r["reference_found_in_search"] or r["entered"] for r in rows),"Includes a site offered from search snippet evidence.")
    add("Two-query newly retrieved reference",sum(bool(r["two_query_reference_ranks"]) and not r["reference_found_in_search"] for r in rows),"Observed model-free expanded condition.")
    add("Two-query correct website domains",sum(web(r["two_query_prediction"])==r["reference_domain"] for r in rows),"Observed model-free expanded condition.")
    add("Returned outside raw-result funnel",sum(r["success"] and not r["reference_found_in_search"] for r in rows),"Check snippet/email/redirect paths in per-company traces.")
    csv_file("counterfactual_analysis", counters)
    dump(OUT/"dashboard_data.json",dict(companies=rows,funnel=funnel,failures=failure,metrics=counters))
    template=(Path(__file__).parent / "templates/website_diagnostics.html").read_text("utf8")
    data=load(OUT/"dashboard_data.json")
    (OUT/"diagnostic_dashboard.html").write_text(template.replace("__DATA__",json.dumps(data).replace("<",r"\u003c")),"utf8")
    print(funnel, failure, counters)


if __name__ == "__main__":
    main()
