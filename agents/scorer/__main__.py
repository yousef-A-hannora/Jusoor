"""CLI entry point for Agent 5 (Need Scorer).

Examples:
    uv run python -m agents.scorer --profile agents/profiler/samples/netpack_profile.json --leads agents/identifier/samples/output_example.json --offline
    uv run python -m agents.scorer --profile profile.json --leads leads.json --golden-only --max-credits 50 --output scored.json --report report.md --html report.html
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from agents.scorer.agent import NeedScorerAgent
from agents.scorer.live_search import LiveSignalSearcher
from agents.scorer.report import render_html_report, render_markdown_report
from agents.scorer.schemas import GoldenCreditPolicy
from agents.scorer.signals import PostgresSignalProvider
from shared.schemas.output_schemas import CompanyProfile

load_dotenv()


def _load_leads(path: Path) -> list[dict[str, Any]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict) and isinstance(raw.get("leads"), list):
        return raw["leads"]
    raise ValueError(f"Unsupported leads JSON structure in {path}; expected a list or an object with 'leads'.")


def _print_summary(response) -> None:
    s = response.run.summary
    t = response.run.telemetry
    c = response.run.credits
    print(
        f"Need Scorer | company={response.run.profile_company} | mode={response.run.mode} | "
        f"lang={response.run.output_language} | weights={response.run.weight_profile_version}"
    )
    print(
        f"Summary: received={s.get('received', 0)} scored={s.get('scored', 0)} "
        f"skipped={s.get('skipped', 0)} hot={s.get('hot', 0)} warm={s.get('warm', 0)} later={s.get('later', 0)}"
    )
    credit_alloc = str(c.allocated) if c.allocated is not None else "unlimited"
    print(
        f"Credits: golden_only={c.golden_only} used={c.used}/{credit_alloc} "
        f"golden_scored={c.golden_leads_scored}"
    )
    print(
        f"Telemetry: duration={t.duration_seconds:.3f}s ({t.seconds_per_lead:.3f}s/lead) | "
        f"searxng={t.searxng_queries} (cache_hits={t.searxng_cache_hits}) | "
        f"llm_calls={t.llm_calls} tokens={t.llm_total_tokens} est_cost=${t.estimated_cost_usd:.5f}"
    )
    if t.urls_checked > 0:
        print(
            f"URL Check: checked={t.urls_checked} ok={t.urls_valid} "
            f"repaired={t.urls_repaired} bot_blocked={t.urls_bot_blocked} dropped={t.urls_dropped}"
        )
    if response.leads:
        print("\nRanked leads:")
        for lead in response.leads:
            top_reason = lead.reasons[0].text[:80] if lead.reasons else lead.why_now[:80]
            print(
                f"  #{lead.rank:<2} {lead.need_score:>3}/100 [{lead.band.upper():<5}] "
                f"conf={lead.score_confidence:<6} | {lead.company_name} | {top_reason}"
            )
    if response.skipped_leads:
        print(f"\nSkipped leads ({len(response.skipped_leads)}):")
        for sk in response.skipped_leads:
            print(f"  - {sk.company_name} ({sk.company_id}): {sk.reason}")


async def _run(args: argparse.Namespace) -> int:
    profile = CompanyProfile.model_validate_json(Path(args.profile).read_text(encoding="utf-8"))
    leads = _load_leads(Path(args.leads))

    pg_dsn = args.pg_dsn or os.getenv("JUSOOR_PG_DSN", "")
    signal_provider = PostgresSignalProvider(dsn=pg_dsn) if pg_dsn else None
    live_searcher = LiveSignalSearcher() if args.live_search else None
    policy = GoldenCreditPolicy(
        golden_only=args.golden_only,
        max_credits=args.max_credits,
    )

    agent = NeedScorerAgent(
        signal_provider=signal_provider,
        live_searcher=live_searcher,
    )
    try:
        response = await agent.score(
            profile,
            leads,
            use_llm=not args.offline,
            output_language=args.lang,
            enable_live_search=args.live_search,
            validate_urls=args.validate_urls,
            credit_policy=policy,
        )
    finally:
        if signal_provider is not None:
            signal_provider.close()

    _print_summary(response)

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(response.model_dump_json(indent=2), encoding="utf-8")
        print(f"\nWrote JSON output: {out_path}")

    if args.report:
        rep_path = Path(args.report)
        rep_path.parent.mkdir(parents=True, exist_ok=True)
        rep_path.write_text(render_markdown_report(response), encoding="utf-8")
        print(f"Wrote Markdown report: {rep_path}")

    if args.html:
        html_path = Path(args.html)
        html_path.parent.mkdir(parents=True, exist_ok=True)
        html_path.write_text(render_html_report(response), encoding="utf-8")
        print(f"Wrote HTML XAI report: {html_path}")

    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Agent 5 (Need Scorer) from the command line.")
    parser.add_argument("--profile", required=True, help="Path to CompanyProfile JSON file.")
    parser.add_argument("--leads", required=True, help="Path to leads JSON (list or {'leads': [...] }).")
    parser.add_argument("--offline", action="store_true", help="Force deterministic offline mode (no LLM).")
    parser.add_argument("--live-search", action="store_true", help="Query SearXNG for fresh timing signals.")
    parser.add_argument("--validate-urls", action="store_true", help="Live-validate and repair/drop broken source URLs.")
    parser.add_argument("--golden-only", action="store_true", help="Fast-track only golden/enriched leads.")
    parser.add_argument("--max-credits", type=int, default=None, help="Maximum golden credits to consume.")
    parser.add_argument("--pg-dsn", default="", help="Override JUSOOR_PG_DSN for Postgres signal lookup.")
    parser.add_argument("--lang", choices=("en", "ar"), default=None, help="Force output language (en or ar).")
    parser.add_argument("--output", default="", help="Optional path to write full scored JSON output.")
    parser.add_argument("--report", default="", help="Optional path to write Markdown XAI report.")
    parser.add_argument("--html", default="", help="Optional path to write standalone HTML XAI dashboard.")
    args = parser.parse_args(argv)
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
