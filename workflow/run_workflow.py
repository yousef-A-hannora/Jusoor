"""
Jusoor workflow: one client in, a profile and matched B2B leads out.

    client (website URL | CSV row | plain-text description)
      -> Agent: Profiler    (agents/profiler)   reads the client's site / brief -> CompanyProfile
      -> Agent: Identifier  (agents/identifier) matches the profile against the collector's live database
      -> Agent: Collector   (agents/collector)  the lead pool itself (Postgres, gold/silver/bronze), and when a
                                               buyer category has too few leads it searches for more company
                                               sites and queues them, so the running collector crawls them next

LLM or not:
  - OPENROUTER_API_KEY set: the team's LLM profiler and the identifier's LLM expansion + scoring (as in the README).
  - not set: an offline profiler (rules + the collector's 22K-keyword category dictionary) and the identifier's
    deterministic matching. Same schemas, same output files, so the next agent cannot tell the difference.

Run from the repo root (Jusoor/), with the collector's Postgres up:
    python -m workflow.run_workflow --website https://example.com
    python -m workflow.run_workflow --csv workflow/samples/clients.csv
    python -m workflow.run_workflow --text workflow/samples/client_description.txt
  options: --leads 1000   --no-feed-collector   --offline (force the offline profiler even with a key)
  needs JUSOOR_PG_DSN (postgresql://jusoor:<password>@127.0.0.1:5434/jusoor); keys only in .env / environment.
Output: workflow/output/<client>/profile.json, leads.json, summary.md
"""

import argparse
import asyncio
import json
import os
import re
import time
from pathlib import Path

from agents.identifier.matcher import LeadMatcherAgent
from agents.profiler.agent import CompanyProfilerAgent
from agents.profiler.offline import OfflineProfileExtractor, fold
from agents.profiler.scraper import ScraplingWebsiteScraper
from agents.scorer import (
    GoldenCreditPolicy,
    LiveSignalSearcher,
    NeedScorerAgent,
    PostgresSignalProvider,
    render_html_report,
    render_markdown_report,
)
from shared.config import get_settings
from shared.db.collector_repository import CollectorLeadRepository
from workflow.feedback import feed_collector
from workflow.inputs import inputs_from_args
from workflow.report import summary_md

OUT_DIR = Path(__file__).resolve().parent / "output"


def slug(text):
    return re.sub(r"[^\w\u0600-\u06FF]+", "_", text).strip("_")[:60] or "client"


async def run_one(label, company_input, args, repo, log):
    started = time.time()
    use_llm = bool(os.environ.get("OPENROUTER_API_KEY")) and not args.offline
    if use_llm:
        from agents.profiler.extractor import ProfileExtractor
        extractor = ProfileExtractor()
    else:
        extractor = OfflineProfileExtractor()
    profiler = CompanyProfilerAgent(scraper=ScraplingWebsiteScraper(max_pages=get_settings().max_pages), extractor=extractor)

    log("\n== " + label + "  (profiler: " + ("LLM" if use_llm else "offline") + ")")
    result = await profiler.start(company_input)
    if result.status == "needs_input":         # no person here: record the questions, fill what we can
        log("  profiler asks: " + "; ".join(q.field for q in result.questions))
        answers = {}
        if any(q.field == "geography_served" for q in result.questions):
            answers["geography_served"] = "Egypt, Saudi Arabia, UAE, Kuwait"
        if answers:
            result = await profiler.resume(result.session, answers)
    if result.status != "completed":
        log("  stopped: the profile still misses " + ", ".join(q.field for q in result.questions))
        return {"client": label, "status": "needs_input", "questions": [q.model_dump() for q in result.questions],
                "warnings": result.warnings}
    profile = result.profile
    log("  profile: " + profile.company_name + " | " + profile.primary_domain + " | " + profile.business_model
        + " | " + (profile.country or "?") + " | buyers: " + ", ".join(profile.target_buyer_segments[:4]))

    matcher = LeadMatcherAgent(repository=repo, api_key=None if use_llm else "")
    if use_llm:                                 # the LLM scoring already gives competitors fit 0
        response = await matcher.match(profile, total_leads=args.leads, use_llm=True)
        competitors = 0
    else:                                       # offline: ask for more, drop companies in the client's own category
        response = await matcher.match(profile, total_leads=args.leads * 2, use_llm=False)
        own = fold(profile.primary_domain)
        kept = [lead for lead in response.leads if fold(lead.category) != own]
        competitors = len(response.leads) - len(kept)
        response.leads = kept[:args.leads]
        response.total_requested, response.total_returned = args.leads, len(response.leads)
        response.tier_breakdown = {t: sum(1 for lead in response.leads if lead.tier == t)
                                   for t in ("golden", "bronze", "silver")}
    log("  identifier: " + str(response.total_returned) + " leads " + json.dumps(response.tier_breakdown)
        + (" (" + str(competitors) + " same-category companies left out)" if competitors else ""))

    feedback = None
    if not args.no_feed_collector and response.total_returned < args.leads:
        feedback = await asyncio.to_thread(feed_collector, args.dsn, profile, response, args.leads, log)

    folder = OUT_DIR / slug(profile.company_name or label)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "profile.json").write_text(profile.model_dump_json(indent=2), encoding="utf-8")
    (folder / "leads.json").write_text(response.model_dump_json(indent=2), encoding="utf-8")

    scorer_summary = None
    if not getattr(args, "no_score", False) and response.leads:
        dsn = getattr(args, "dsn", "") or os.getenv("JUSOOR_PG_DSN", "")
        signal_provider = PostgresSignalProvider(dsn=dsn) if dsn else None
        live_search = bool(getattr(args, "live_search", False))
        live_searcher = LiveSignalSearcher() if live_search else None
        policy = GoldenCreditPolicy(
            golden_only=bool(getattr(args, "golden_only", False)),
            max_credits=getattr(args, "max_credits", None),
        )
        scorer = NeedScorerAgent(
            signal_provider=signal_provider,
            live_searcher=live_searcher,
            api_key=None if use_llm else "",
        )
        try:
            scored = await scorer.score(
                profile,
                response.leads,
                use_llm=use_llm,
                enable_live_search=live_search,
                validate_urls=bool(getattr(args, "validate_urls", False)),
                credit_policy=policy,
            )
        finally:
            if signal_provider is not None:
                signal_provider.close()

        (folder / "scored_leads.json").write_text(scored.model_dump_json(indent=2), encoding="utf-8")
        (folder / "scored_report.md").write_text(render_markdown_report(scored), encoding="utf-8")
        (folder / "scored_report.html").write_text(render_html_report(scored), encoding="utf-8")
        scorer_summary = {
            "mode": scored.run.mode,
            "summary": scored.run.summary,
            "credits": scored.run.credits.model_dump(),
            "telemetry": scored.run.telemetry.model_dump(),
        }
        log(
            "  scorer: scored=" + str(scored.run.summary.get("scored", 0))
            + " skipped=" + str(scored.run.summary.get("skipped", 0))
            + " hot=" + str(scored.run.summary.get("hot", 0))
            + " warm=" + str(scored.run.summary.get("warm", 0))
            + " later=" + str(scored.run.summary.get("later", 0))
            + " credits_used=" + str(scored.run.credits.used)
        )

    summary = {"client": label, "status": "completed", "profiler": "LLM" if use_llm else "offline",
               "seconds": round(time.time() - started, 1), "company_name": profile.company_name,
               "primary_domain": profile.primary_domain, "business_model": profile.business_model,
               "country": profile.country, "leads": response.total_returned, "tiers": response.tier_breakdown,
               "warnings": result.warnings, "competitors_left_out": competitors, "collector_feedback": feedback,
               "scorer": scorer_summary, "folder": str(folder)}
    (folder / "summary.md").write_text(summary_md(summary, profile, response), encoding="utf-8")
    return summary


async def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--website", help="the client's website (live)")
    parser.add_argument("--csv", help="CSV of clients: company_name, website, country, description, products_services")
    parser.add_argument("--text", help="a .txt file describing the client's business")
    parser.add_argument("--leads", type=int, default=1000, help="leads per client (default 1000, max 1000)")
    parser.add_argument("--offline", action="store_true", help="offline profiler even when an LLM key is set")
    parser.add_argument("--no-feed-collector", action="store_true", help="do not queue new sites for the collector")
    parser.add_argument("--no-score", action="store_true", help="skip Agent 5 (Need Scorer) after Agent 3")
    parser.add_argument("--golden-only", action="store_true", help="score only golden/enriched leads (fast-track)")
    parser.add_argument("--max-credits", type=int, default=None, help="maximum golden credits for Agent 5")
    parser.add_argument("--live-search", action="store_true", help="allow Agent 5 to search SearXNG for timing signals")
    parser.add_argument("--validate-urls", action="store_true", help="live-validate and repair/drop broken source URLs in Agent 5")
    parser.add_argument("--dsn", default=os.environ.get("JUSOOR_PG_DSN"), help="collector Postgres DSN")
    args = parser.parse_args(argv)
    if not (args.website or args.csv or args.text):
        parser.error("give --website, --csv or --text")
    if not 1 <= args.leads <= 1000:
        parser.error("--leads must be between 1 and 1000")
    if not args.dsn:
        parser.error("set JUSOOR_PG_DSN (the collector's Postgres)")
    repo = CollectorLeadRepository(args.dsn)
    print("lead pool (collector): " + json.dumps(repo.count_by_tier()))
    results = []
    try:
        for label, company_input, reason in inputs_from_args(args):
            if company_input is None:
                print("\n== " + label + "\n  skipped: " + reason)
                results.append({"client": label, "status": "invalid_input", "error": reason})
                continue
            try:
                results.append(await run_one(label, company_input, args, repo, print))
            except Exception as error:          # one client must not stop the others
                print("  failed: " + repr(error)[:300])
                results.append({"client": label, "status": "failed", "error": repr(error)[:500]})
    finally:
        repo.close()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "last_run.json").write_text(json.dumps(results, indent=2, ensure_ascii=False, default=str),
                                           encoding="utf-8")
    print("\nresults: " + str(OUT_DIR / "last_run.json"))
    return results


if __name__ == "__main__":
    asyncio.run(main())
