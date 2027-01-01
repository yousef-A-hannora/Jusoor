"""Fetch versioned production prompts from Langfuse with local prompt fallbacks."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from shared.tracing import langfuse_prompt_kwargs

load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=False)

logger = logging.getLogger("jusoor.prompts")
_configured = bool(
    os.environ.get("LANGFUSE_PUBLIC_KEY", "").strip()
    and os.environ.get("LANGFUSE_SECRET_KEY", "").strip()
)
_warned: set[str] = set()


@dataclass(frozen=True)
class PromptText:
    text: str
    prompt: Any = None

    @property
    def trace_kwargs(self) -> dict[str, Any]:
        return langfuse_prompt_kwargs(self.prompt)


def _compile_fallback(template: str, variables: dict[str, Any]) -> str:
    """Replace Langfuse-style variables in the local fallback without touching JSON braces."""
    result = template
    for key, value in variables.items():
        result = result.replace("{{" + key + "}}", str(value))
    return result


@lru_cache(maxsize=1)
def _client():
    from langfuse import get_client

    return get_client()


def get_prompt(name: str, fallback: str, **variables: Any) -> PromptText:
    """Load the production text prompt, or use the same-version code fallback.

    Langfuse's SDK caches fetched prompts. Fetch errors and missing variables are
    non-fatal so an unavailable prompt service does not stop an LLM workflow.
    """
    fallback_text = _compile_fallback(fallback, variables)
    if not _configured:
        return PromptText(fallback_text)
    try:
        prompt = _client().get_prompt(name, label="production", type="text")
        text = prompt.compile(**variables) if variables else str(prompt.prompt)
        if not isinstance(text, str):
            raise TypeError("expected a text prompt")
        return PromptText(text=text, prompt=prompt)
    except Exception as exc:
        if name not in _warned:
            logger.warning("Langfuse prompt %s unavailable; using the code fallback (%s)", name, type(exc).__name__)
            _warned.add(name)
        return PromptText(fallback_text)


__all__ = ["PromptText", "get_prompt"]
