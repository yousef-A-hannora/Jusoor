import os
import sys
from functools import lru_cache
from pathlib import Path
from typing import Literal

from dotenv import dotenv_values
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[1]
# agent 1 is its own project in this folder (package `harness`)
COLLECTOR_DIR = Path(os.environ.get("JUSOOR_HARNESS_DIR", ROOT / "agents" / "collector"))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env", extra="ignore")
    app_name: str = "Jusoor"
    app_version: str = "0.1.0"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    openrouter_api_key: SecretStr = SecretStr("")
    profile_model: str = "openrouter/free" 
    leads_model: str = "openrouter/free"
    leads_db_path: str = "data/jusoor_levels.duckdb"
    gold_lead_threshold: int = 100
    enricher_timeout: float = 60.0
    scorer_url: str = ""
    enricher_url: str = ""
    scrapling_internal_requests: int = 3
    max_pages: int = 12
    timeout: int = 20
    max_response_bytes: int = 2_000_000
    max_text_per_page: int = 7000
    request_delay: float = 0.4


@lru_cache
def get_settings() -> Settings:
    return Settings()


def setting(name: str, default: str | None = None) -> str:
    """A value from the environment or .env."""
    value = os.environ.get(name) or dotenv_values(ROOT / ".env").get(name) or default
    if not value:
        raise RuntimeError(f"set {name} in .env")
    return value


def pg_dsn() -> str:
    """The Postgres every service shares."""
    return setting("JUSOOR_PG_DSN")


def use_collector() -> None:
    """Make the collector's package `harness` importable (agent 1 is its own project)."""
    if str(COLLECTOR_DIR) not in sys.path:
        sys.path.append(str(COLLECTOR_DIR))
