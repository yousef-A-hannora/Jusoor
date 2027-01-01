"""Enricher configuration loaded from environment / .env."""

from functools import lru_cache
from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[2]


class EnricherSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", extra="ignore")

    # Databases
    jusoor_pg_dsn: str = ""
    leads_db_path: str = str(ROOT / "data" / "jusoor_levels.duckdb")
    enricher_disable_write_verification: bool = False
    enricher_prioritize_silver: bool = False

    # Search
    jusoor_searxng_url: str = "http://127.0.0.1:8888"
    search_pause_seconds: float = 1.5
    max_queries_per_lead: int = 12
    enricher_max_domains: int = 0  # Opt in explicitly to generated domain guesses.
    enricher_reliability_v2: bool = False
    enricher_dns_preflight: bool = False
    enricher_fallback_key: SecretStr = SecretStr("")
    enricher_fallback_url: str = ""
    enricher_fallback_model: str = ""
    enricher_exploratory_visits: int = 2
    enricher_max_unique_domains: int = 3
    enricher_max_page_attempts: int = 6
    enricher_max_seconds: int = 150
    enricher_max_stale: int = 6
    enricher_min_site_score: float = 0.0
    enricher_max_calls: int = 4
    enricher_retries: int = 1
    enricher_max_browser_visits: int = 1

    # Fetching
    user_agent: str = "JusoorEnricher/1.0 (+https://github.com/yousef-A-hannora/Jusoor)"
    request_timeout: int = 15
    site_delay_seconds: float = 2.0
    max_response_bytes: int = 1_500_000
    max_pages_per_site: int = 3
    use_scrapling_websites: bool = False
    use_stealthy_social: bool = False  # Legacy setting. Public HTTP only.

    # Social circuit breaker
    social_enabled: bool = True
    social_circuit_threshold: int = 3
    social_cooldown_seconds: float = 300.0

    # LLM (OpenAI-compatible)
    sovereigneg_api_key: SecretStr = SecretStr("")
    sovereigneg_model: str = "SovereignEG/Qwen4-35B-A3B"
    openrouter_api_key: SecretStr = SecretStr("")
    openrouter_base_url: str = ""          # the project's key may belong to another provider with the same API
    groq_api_key: SecretStr = SecretStr("")
    enricher_base_url: str = ""
    enricher_cache_ttl_seconds: int = 86400
    enricher_model: str = "openrouter/free"

    # Worker
    worker_concurrency: int = 2
    worker_poll_seconds: float = 2.0
    max_attempts: int = 3
    output_dir: str = str(ROOT / "data" / "enricher")

    def llm_credentials(self) -> tuple[str, str | None, str]:
        """Prefer SovereignEG, then OpenRouter, then Groq."""
        sovereign_key = self.sovereigneg_api_key.get_secret_value().strip()
        if sovereign_key:
            return sovereign_key, "https://backend.sovereigneg.com/v1", self.sovereigneg_model.strip()
        or_key = self.openrouter_api_key.get_secret_value().strip()
        if or_key:
            base = self.enricher_base_url.strip() or self.openrouter_base_url.strip() or "https://openrouter.ai/api/v1"
            model = self.enricher_model
            if "sovereigneg.com" in base and model == "openrouter/free":
                model = self.sovereigneg_model.strip()
            return or_key, base, model
        gq_key = self.groq_api_key.get_secret_value().strip()
        if gq_key:
            base = self.enricher_base_url.strip() or "https://api.groq.com/openai/v1"
            model = self.enricher_model if self.enricher_model != "openrouter/free" else "qwen/qwen3.8-27b"
            return gq_key, base, model
        return "", None, self.enricher_model


@lru_cache
def get_enricher_settings() -> EnricherSettings:
    return EnricherSettings()
