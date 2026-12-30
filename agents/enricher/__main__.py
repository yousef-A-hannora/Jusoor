"""CLI entrypoint for Agent 4 (Enricher): eval-snapshot | eval | init | seed | run-once | run | stats."""

import argparse
import json
import logging
from functools import partial
from pathlib import Path

from agents.enricher.config import get_enricher_settings
from agents.enricher.eval import llm_judge_description, render_markdown_report, run_eval, snapshot_gold_duckdb
from agents.enricher.extractor import LLMFieldExtractor
from agents.enricher.identity import llm_judge_candidate
from agents.enricher.pipeline import EnrichmentPipeline
from agents.enricher.queue import PostgresJobQueue, init_schema, seed_jobs
from agents.enricher.tools.fetcher import PoliteFetcher
from agents.enricher.tools.search import SearxngSearchTool, SqliteQueryCache
from agents.enricher.tools.social import FacebookLookupTool
from agents.enricher.tools.writer import DryRunWriter, PostgresWriter
from agents.enricher.worker import EnrichmentWorker


def build_pipeline(*, dry_run: bool = False, adaptive: bool | None = None) -> EnrichmentPipeline:
    cfg = get_enricher_settings()
    cache = SqliteQueryCache(Path(cfg.output_dir) / "query_cache.sqlite")
    search_tool = SearxngSearchTool(
        base_url=cfg.jusoor_searxng_url,
        pause_seconds=cfg.search_pause_seconds,
        timeout=cfg.request_timeout,
        cache=cache,
    )
    fetcher = PoliteFetcher(
        user_agent=cfg.user_agent,
        timeout=cfg.request_timeout,
        site_delay_seconds=cfg.site_delay_seconds,
        max_bytes=cfg.max_response_bytes,
    )
    api_key, base_url, model = cfg.llm_credentials()
    extractor = LLMFieldExtractor(api_key=api_key, base_url=base_url, model=model)
    extractor.session.cache_path = Path(cfg.output_dir) / "evidence.sqlite"
    extractor.session.cache_ttl = cfg.enricher_cache_ttl_seconds
    judge_fn = (
        (
            lambda name, country, city, cands, known=None: llm_judge_candidate(
                name,
                country,
                city,
                cands,
                session=extractor.session,
                known_hints=known,
            )
        )
        if api_key
        else None
    )
    social_tool = FacebookLookupTool(
        search_tool=search_tool,
        fetcher=fetcher,
        enabled=cfg.social_enabled,
        circuit_threshold=cfg.social_circuit_threshold,
        cooldown_seconds=cfg.social_cooldown_seconds,
        use_stealthy=cfg.use_stealthy_social,
        judge_fn=judge_fn,
    )
    writer = DryRunWriter() if (dry_run or not cfg.jusoor_pg_dsn) else PostgresWriter(cfg.jusoor_pg_dsn)
    pipeline_type = EnrichmentPipeline
    use_adaptive = cfg.enricher_adaptive if adaptive is None else adaptive
    if use_adaptive:
        from agents.enricher.adaptive import AdaptivePipeline
        pipeline_type = AdaptivePipeline
    return pipeline_type(
        search_tool=search_tool,
        fetcher=fetcher,
        social_tool=social_tool,
        extractor=extractor,
        writer=writer,
        max_pages_per_site=cfg.max_pages_per_site,
        max_queries_per_lead=cfg.max_queries_per_lead,
    )


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = get_enricher_settings()

    parser = argparse.ArgumentParser(prog="python -m agents.enricher")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_snap = sub.add_parser("eval-snapshot", help="Freeze a stratified Gold sample from DuckDB")
    p_snap.add_argument("--duckdb", default=cfg.leads_db_path)
    p_snap.add_argument("--size", type=int, default=100)
    p_snap.add_argument("--seed", type=int, default=42)
    p_snap.add_argument("--out", default=str(Path(cfg.output_dir) / "gold_100.json"))

    p_eval = sub.add_parser("eval", help="Run masked Gold hold-out evaluation (strict dry-run)")
    p_eval.add_argument("--snapshot", default=str(Path(cfg.output_dir) / "gold_100.json"))
    p_eval.add_argument("--mode", choices=["silver", "bronze-website", "bronze-hard"], default="silver")
    p_eval.add_argument("--limit", type=int, default=None)
    p_eval.add_argument("--out-dir", default=str(Path(cfg.output_dir) / "eval"))

    sub.add_parser("init", help="Create enrich.* tables in PostgreSQL")

    p_seed = sub.add_parser("seed", help="Enqueue Silver or Bronze records in PostgreSQL")
    p_seed.add_argument("--tier", choices=["silver", "bronze"], default="silver")
    p_seed.add_argument("--limit", type=int, default=100)

    p_once = sub.add_parser("run-once", help="Process one batch from the PostgreSQL queue")
    p_once.add_argument("--limit", type=int, default=5)

    p_run = sub.add_parser("run", help="Run the continuous enrichment worker")
    p_run.add_argument("--batch-size", type=int, default=cfg.worker_concurrency)

    sub.add_parser("stats", help="Show PostgreSQL enrichment queue stats")

    args = parser.parse_args()
    if args.cmd in ("run", "run-once", "seed", "init"):
        # This older worker writes to core.companies itself: no trial, no approval, no quality check, no vector.
        raise SystemExit("Use the project's service: python -m agents.enricher.service (same engine, shared queue, a person approves).")

    if args.cmd == "eval-snapshot":
        sample = snapshot_gold_duckdb(args.duckdb, size=args.size, seed=args.seed, out_path=args.out)
        print(f"Saved {len(sample)} stratified Gold companies to {args.out}")
    elif args.cmd == "eval":
        pipeline = build_pipeline(dry_run=True)
        api_key, base_url, model = cfg.llm_credentials()
        judge = partial(llm_judge_description, api_key=api_key, base_url=base_url, model=model)
        report = run_eval(
            args.snapshot,
            pipeline,
            mode=args.mode,
            limit=args.limit,
            out_dir=args.out_dir,
            description_judge=judge if api_key else None,
            industry_judge=partial(judge, field="industry") if api_key else None,
        )
        print(render_markdown_report(report))
    elif args.cmd == "init":
        if not cfg.jusoor_pg_dsn:
            raise SystemExit("Set JUSOOR_PG_DSN in .env first.")
        init_schema(cfg.jusoor_pg_dsn)
        print("Created enrich.* schema tables.")
    elif args.cmd == "seed":
        if not cfg.jusoor_pg_dsn:
            raise SystemExit("Set JUSOOR_PG_DSN in .env first.")
        count = seed_jobs(cfg.jusoor_pg_dsn, tier=args.tier, limit=args.limit)
        print(f"Queued {count} {args.tier} jobs.")
    elif args.cmd == "run-once":
        if not cfg.jusoor_pg_dsn:
            raise SystemExit("Set JUSOOR_PG_DSN in .env first.")
        worker = EnrichmentWorker(
            PostgresJobQueue(cfg.jusoor_pg_dsn), build_pipeline(dry_run=False),
            concurrency=cfg.worker_concurrency, max_attempts=cfg.max_attempts,
        )
        done = worker.run_once(limit=args.limit)
        print(f"Processed {done} jobs.")
    elif args.cmd == "run":
        if not cfg.jusoor_pg_dsn:
            raise SystemExit("Set JUSOOR_PG_DSN in .env first.")
        worker = EnrichmentWorker(
            PostgresJobQueue(cfg.jusoor_pg_dsn),
            build_pipeline(dry_run=False),
            batch_size=args.batch_size,
            concurrency=cfg.worker_concurrency,
            poll_seconds=cfg.worker_poll_seconds,
            max_attempts=cfg.max_attempts,
        )
        worker.run_forever()
    elif args.cmd == "stats":
        if not cfg.jusoor_pg_dsn:
            raise SystemExit("Set JUSOOR_PG_DSN in .env first.")
        print(json.dumps(PostgresJobQueue(cfg.jusoor_pg_dsn).stats(), indent=2))


if __name__ == "__main__":
    main()
