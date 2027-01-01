"""Construct the adaptive pipeline for workers, sampling and evaluation."""

from pathlib import Path

from agents.enricher.config import get_enricher_settings
from agents.enricher.integrations.candidate_judge import llm_judge_candidate
from agents.enricher.integrations.fetcher import PoliteFetcher
from agents.enricher.integrations.search import SearxngSearchTool, SqliteQueryCache
from agents.enricher.integrations.llm import ProviderSession
from agents.enricher.integrations.social import FacebookLookupTool
from agents.enricher.runtime.writer import DryRunWriter, PostgresWriter
from agents.enricher.workflow.adaptive import AdaptivePipeline
from agents.enricher.workflow.deferred import DeferredStore
from agents.enricher.workflow.extractor import LLMFieldExtractor


def build_pipeline(
    *,
    dry_run: bool = False,
    output_dir: str | Path | None = None,
    search_tool: SearxngSearchTool | None = None,
    fetcher: PoliteFetcher | None = None,
    disable_social: bool = False,
) -> AdaptivePipeline:
    cfg = get_enricher_settings()
    folder = Path(output_dir or cfg.output_dir)
    if search_tool is None:
        search_tool = SearxngSearchTool(
            base_url=cfg.jusoor_searxng_url,
            pause_seconds=cfg.search_pause_seconds,
            timeout=cfg.request_timeout,
            cache=SqliteQueryCache(folder / "query_cache.sqlite"),
        )
    if fetcher is None:
        fetcher = PoliteFetcher(
            user_agent=cfg.user_agent,
            timeout=cfg.request_timeout,
            site_delay_seconds=cfg.site_delay_seconds,
            max_bytes=cfg.max_response_bytes,
            render_websites=cfg.use_scrapling_websites,
            max_browser_visits=cfg.enricher_max_browser_visits,
        )
    api_key, base_url, model = cfg.llm_credentials()
    extractor = LLMFieldExtractor(api_key=api_key, base_url=base_url, model=model)
    extractor.session.max_calls = cfg.enricher_max_calls
    extractor.session.retries = cfg.enricher_retries
    extractor.session.cache_path = folder / "evidence.sqlite"
    extractor.session.cache_ttl = cfg.enricher_cache_ttl_seconds
    if cfg.enricher_fallback_url and cfg.enricher_fallback_model and cfg.enricher_fallback_key.get_secret_value():
        extractor.session.fallback = ProviderSession(
            cfg.enricher_fallback_key.get_secret_value(), cfg.enricher_fallback_url, cfg.enricher_fallback_model
        )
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
        enabled=cfg.social_enabled and not disable_social,
        circuit_threshold=cfg.social_circuit_threshold,
        cooldown_seconds=cfg.social_cooldown_seconds,
        use_stealthy=cfg.use_stealthy_social,
        judge_fn=judge_fn,
    )
    writer = (
        DryRunWriter()
        if dry_run or not cfg.jusoor_pg_dsn
        else PostgresWriter(
            cfg.jusoor_pg_dsn,
            disable_verification=cfg.enricher_disable_write_verification,
        )
    )
    return AdaptivePipeline(
        search_tool=search_tool,
        fetcher=fetcher,
        social_tool=social_tool,
        extractor=extractor,
        writer=writer,
        max_pages_per_site=cfg.max_pages_per_site,
        max_queries_per_lead=cfg.max_queries_per_lead,
        max_domains=cfg.enricher_max_domains,
        max_unique_domains=cfg.enricher_max_unique_domains,
        max_page_attempts=cfg.enricher_max_page_attempts,
        exploratory_limit=cfg.enricher_exploratory_visits,
        max_seconds=cfg.enricher_max_seconds,
        max_stale=cfg.enricher_max_stale,
        min_site_score=cfg.enricher_min_site_score,
        reliability_v2=cfg.enricher_reliability_v2,
        dns_preflight=cfg.enricher_dns_preflight,
        deferred=DeferredStore(folder / "pending") if cfg.enricher_reliability_v2 else None,
    )
