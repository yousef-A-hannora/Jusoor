"""Select a candidate from a bounded list using the configured provider."""

import json
from typing import Any

from agents.enricher.integrations.llm import ProviderSession
from agents.enricher.prompts import IDENTITY_JUDGE_PROMPT
from shared.prompts import get_prompt


def llm_judge_candidate(
    company_name: str,
    country: str,
    city: str | None,
    candidates: list[dict[str, Any]],
    *,
    session: ProviderSession,
    known_hints: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Optional bounded LLM tie-breaker (uses all known record hints: phone, address, industry, website)."""
    if not candidates:
        return None
    options = [{"id": i, "title": c["title"][:120], "url": c["url"][:140],
                "snippet": c["snippet"][:240]} for i, c in enumerate(candidates)]
    location = f"{city}, {country}" if city else country
    hint_lines = []
    if known_hints:
        for key in ("phone", "email", "address", "industry", "website", "domain"):
            val = known_hints.get(key)
            if val:
                hint_lines.append(f"{key}: {val}")
    hints_block = ("Known record hints: " + "; ".join(hint_lines) + "\n") if hint_lines else ""
    prompt = get_prompt(
        "jusoor/enricher/judge-official-page",
        IDENTITY_JUDGE_PROMPT,
        company_name=company_name,
        location=location,
        hints_block=hints_block,
        candidates=json.dumps(options, ensure_ascii=False),
    )
    key, cached = session.cached("judge", prompt.text, candidates)
    parsed = cached or session.request("judge", prompt.text, **prompt.trace_kwargs)
    index = parsed.get("id")
    if type(index) is not int or not 0 <= index < len(candidates):
        return None
    if cached is None:
        session.remember(key, {"id": index, "confidence": parsed.get("confidence")})
    return {"url": candidates[index]["url"], "confidence": parsed.get("confidence")}
