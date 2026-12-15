from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[3]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=ROOT / ".env")
    app_name: str = "Jusoor"
    app_version: str = "0.1.0"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    openrouter_api_key: SecretStr = SecretStr("")
    profilemodel: str = "openrouter/free"
    scrapling_internal_request: int = 3
    max_pages: int = 12
    timeout: int = 20
    max_response_bytes: int = 2_000_000
    max_text_per_page: int = 7000
    request_delay: float = 0.4


@lru_cache
def get_settings() -> Settings:
    return Settings()
