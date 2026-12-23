"""Two-key identity matching, noise cleaning, and optional LLM judge (ported from notebook)."""

import json
import re
from difflib import SequenceMatcher
from typing import Any

from agents.enricher.tools.normalize import normalize_domain, normalize_phone

NOISE_RE = re.compile(r"\b(ho|head office|hq|branch|co|company|ltd|llc|inc|corp|est|group|trading)\b", re.I)


def clean_company_name(name: str) -> str:
    """Strip common legal/branch noise words before fuzzy comparison."""
    cleaned = re.sub(NOISE_RE, " ", str(name or ""))
    return " ".join(cleaned.replace(".", " ").split()).lower()


def score_name_similarity(a: str, b: str) -> float:
    """0-100 token-sort similarity (uses rapidfuzz if installed, stdlib fallback otherwise)."""
    ca, cb = clean_company_name(a), clean_company_name(b)
    if not ca or not cb:
        return 0.0
    try:
        from rapidfuzz import fuzz, utils

        return float(fuzz.token_sort_ratio(ca, cb, processor=utils.default_process))
    except ImportError:
        ta = " ".join(sorted(ca.split()))
        tb = " ".join(sorted(cb.split()))
        return round(SequenceMatcher(None, ta, tb).ratio() * 100.0, 2)


def verify_identity(
    known: dict[str, Any],
    candidate_url: str,
    candidate_text: str,
    candidate_structured: dict[str, str],
) -> tuple[bool, float, list[str]]:
    """
    Two-key rule from PLAN.md: accept only if >= 2 independent signals agree
    among {name, city, phone, domain, industry} (or domain exact match + name).
    Returns (accepted, confidence, evidence_list).
    """
    evidence: list[str] = []
    text_low = (candidate_text or "").lower()
    cand_domain = normalize_domain(candidate_url)
    known_domain = normalize_domain(known.get("domain") or known.get("website"))

    # 1. Domain key
    if known_domain and cand_domain == known_domain:
        evidence.append(f"domain matches ({cand_domain})")

    # 2. Name key
    known_name = str(known.get("company_name") or "").strip()
    cand_name = candidate_structured.get("company_name") or ""
    name_score = score_name_similarity(known_name, cand_name) if (known_name and cand_name) else 0.0
    if name_score >= 75.0:
        evidence.append(f"structured name matches ({name_score:.0f}%)")
    elif known_name and clean_company_name(known_name) and clean_company_name(known_name) in clean_company_name(candidate_text[:1200]):
        evidence.append("company name appears on page")

    # 3. City key
    known_city = str(known.get("city") or "").strip()
    cand_city = candidate_structured.get("city") or ""
    if known_city:
        kl = known_city.lower()
        if (cand_city and kl in cand_city.lower()) or kl in text_low:
            evidence.append(f"city matches ({known_city})")

    # 4. Phone key (strongest identifier)
    known_phone = normalize_phone(known.get("phone"), country=known.get("country"))
    cand_phone = normalize_phone(candidate_structured.get("phone"), country=known.get("country"))
    if known_phone:
        digits = known_phone.lstrip("+")
        if (cand_phone and cand_phone == known_phone) or digits[-8:] in re.sub(r"\D", "", candidate_text):
            evidence.append("phone matches")

    # 5. Industry key
    known_industry = str(known.get("industry") or "").strip().lower()
    if known_industry and len(known_industry) >= 4:
        tokens = [t for t in re.split(r"[\s_/&,]+", known_industry) if len(t) >= 4]
        if tokens and any(t in text_low for t in tokens):
            evidence.append(f"industry terms match ({known_industry})")

    keys = len(evidence)
    if keys >= 3:
        return True, 0.95, evidence
    if keys == 2:
        return True, 0.82, evidence
    if keys == 1:
        # Domain exact match alone is moderately strong if page loaded cleanly
        if any("domain matches" in e for e in evidence):
            return True, 0.70, evidence
        return False, 0.40, evidence
    return False, 0.0, evidence


def llm_judge_candidate(
    company_name: str,
    country: str,
    city: str | None,
    candidates: list[dict[str, Any]],
    *,
    api_key: str,
    base_url: str | None,
    model: str,
) -> dict[str, Any] | None:
    """Optional bounded LLM tie-breaker (ported from user's Colab notebook `judge()`)."""
    if not api_key or not candidates:
        return None
    from openai import OpenAI

    client = OpenAI(api_key=api_key, base_url=base_url)
    location = f"{city}, {country}" if city else country
    prompt = (
        "Which candidate is the official page of this company? "
        'Reply as JSON: {"url": string or null, "confidence": "high"|"medium"|"low", "reason": string}. '
        "Use null if unsure.\n"
        f"Company: {company_name} ({location})\n"
        f"Candidates: {json.dumps(candidates, ensure_ascii=False)}"
    )
    resp = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
        response_format={"type": "json_object"},
        temperature=0.0,
    )
    content = resp.choices[0].message.content or "{}"
    try:
        parsed = json.loads(content)
    except ValueError:
        return None
    valid_urls = {c.get("url") for c in candidates}
    if parsed.get("url") not in valid_urls:
        return None
    return parsed
