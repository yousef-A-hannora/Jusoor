"""Bounded LLM field extractor with verbatim snippet verification (ported from notebook)."""

import json
import logging
from typing import Any

from agents.enricher.tools.normalize import normalize_field, squash_for_match
from shared.schemas.enrichment_schemas import FieldEvidence

log = logging.getLogger("jusoor.enricher.extractor")

VERBATIM_FIELDS = {"phone", "email", "website"}
ALLOWED_COUNTRIES = ("EG", "SA", "AE", "KW", "BH", "QA", "OM", "JO", "MENA")


def verify_extracted_fields(
    raw_data: dict[str, Any],
    source_text: str,
    source_url: str,
    *,
    requested_fields: list[str],
    country: str | None = None,
    company_name: str | None = None,
    method: str = "llm",
) -> dict[str, FieldEvidence]:
    """
    Deterministic anti-hallucination gate:
    - Keeps only requested fields.
    - Verifies phone/email/website appear verbatim in `source_text` (Arabic-Indic digit aware).
    - Cleans/normalizes every accepted value (E.164, domain, generic email, description rules).
    """
    squashed_text = squash_for_match(source_text)
    verified: dict[str, FieldEvidence] = {}

    for field in requested_fields:
        entry = raw_data.get(field)
        if isinstance(entry, dict):
            raw_val = entry.get("value")
            snippet = str(entry.get("snippet") or "").strip()
            try:
                conf = float(entry.get("confidence", 0.75))
            except (TypeError, ValueError):
                conf = 0.75
        else:
            raw_val = entry
            snippet = ""
            conf = 0.75

        if not raw_val:
            continue
        raw_str = str(raw_val).strip()
        if not raw_str:
            continue

        # Verbatim check for contact/url fields (from notebook's `verify()`)
        if field in VERBATIM_FIELDS and squash_for_match(raw_str) not in squashed_text:
            continue

        # Snippet grounding check when snippet is supplied
        # (Relaxed for `industry` since it is an inferred category rather than a verbatim quote.)
        if field != "industry" and snippet and len(snippet) >= 10:
            if squash_for_match(snippet)[:30] not in squashed_text:
                continue

        cleaned = normalize_field(field, raw_str, country=country, company_name=company_name)
        if not cleaned:
            continue

        verified[field] = FieldEvidence(
            value=cleaned,
            source_url=source_url,
            snippet=snippet[:300],
            confidence=max(0.0, min(1.0, conf)),
            method=method,
        )

    return verified


def compact_source_text(text: str, *, max_chars: int = 2400) -> str:
    """Deduplicate lines and drop short nav/noise tokens to cut LLM input tokens."""
    seen: set[str] = set()
    kept: list[str] = []
    total = 0
    for raw_line in (text or "").splitlines():
        line = " ".join(raw_line.split()).strip()
        if len(line) < 6:
            continue
        key = line.lower()
        if key in seen:
            continue
        seen.add(key)
        kept.append(line)
        total += len(line) + 1
        if total >= max_chars:
            break
    return "\n".join(kept)[:max_chars]


class LLMFieldExtractor:
    """Calls an OpenAI-compatible LLM (OpenRouter / Groq) only for still-missing fields."""

    def __init__(self, api_key: str, base_url: str | None, model: str):
        self.api_key = api_key
        self.base_url = base_url
        self.model = model

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def extract(
        self,
        company_name: str,
        country: str,
        missing_fields: list[str],
        source_text: str,
        source_url: str,
        *,
        method: str = "llm",
    ) -> dict[str, FieldEvidence]:
        if not self.available or not missing_fields or not source_text.strip():
            return {}

        from openai import OpenAI

        compact = compact_source_text(source_text, max_chars=2400)
        if not compact:
            return {}

        client = OpenAI(api_key=self.api_key, base_url=self.base_url)
        prompt = (
            f"Extract ONLY the requested facts about '{company_name}' ({country}) from TEXT. "
            "Never invent values.\n"
            f"Fields: {missing_fields}\n"
            'JSON format: {field: null or {"value": str, "snippet": "exact quote <=120 chars", "confidence": 0.0-1.0}}.\n'
            "Copy phone, email, website verbatim. For description: 2 concise factual sentences.\n"
            f"TEXT:\n{compact}"
        )
        try:
            resp = client.chat.completions.create(
                model=self.model,
                messages=[{"role": "user", "content": prompt}],
                response_format={"type": "json_object"},
                temperature=0.0,
            )
            payload = json.loads(resp.choices[0].message.content or "{}")
        except Exception as exc:
            log.warning("LLMFieldExtractor failed for %s: %s: %s", company_name, type(exc).__name__, str(exc)[:200])
            return {}

        return verify_extracted_fields(
            payload,
            source_text,
            source_url,
            requested_fields=missing_fields,
            country=country,
            company_name=company_name,
            method=method,
        )
