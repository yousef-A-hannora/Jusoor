"""Two-key identity matching, noise cleaning, and optional LLM judge (ported from notebook)."""

import json
import re
from difflib import SequenceMatcher
from typing import Any

from agents.enricher.tools.normalize import normalize_domain, normalize_phone

from agents.enricher.llm import ProviderSession

NOISE_RE = re.compile(r"\b(ho|head office|hq|branch|co|company|ltd|llc|inc|corp|est|group|trading)\b", re.I)
ARABIC_NORM_MAP = str.maketrans("أإآةى", "اااهي")
ARABIC_PREFIX_RE = re.compile(r"^(?:لل|ال|وال|بال|كال)")


CITY_ALIASES = (
    ("دبي", "dubai"), ("أبو ظبي", "أبوظبي", "abu dhabi", "abudhabi"),
    ("مدينة الكويت", "kuwait city"), ("الغردقة", "hurghada"),
    ("تبوك", "tabuk"), ("القاهرة", "cairo"), ("الأقصر", "luxor"),
    ("الرياض", "riyadh"), ("جدة", "jeddah"),
)


def mentions_city(city: str, text: str) -> bool:
    key = re.sub(r"[-\s]+", " ", city.casefold()).strip()
    names = next((group for group in CITY_ALIASES if key in group), (key,))
    normalized = re.sub(r"[-\s]+", " ", text.casefold())
    return any(name and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", normalized) for name in names)


def _norm_arabic(text: str) -> str:
    return (text or "").translate(ARABIC_NORM_MAP)


def significant_tokens(text: str) -> set[str]:
    """Normalized word tokens (>= 3 chars), folding Arabic prefixes (`ال`, `لل`) and hamzas."""
    norm = _norm_arabic(clean_company_name(text))
    out: set[str] = set()
    for raw in re.findall(r"[a-z0-9\u0600-\u06ff]+", norm):
        tok = ARABIC_PREFIX_RE.sub("", raw) if len(raw) >= 5 else raw
        if len(tok) >= 3:
            out.add(tok)
    return out


def is_hit_relevant(company_name: str, title: str, snippet: str = "") -> bool:
    """True when a search hit's title/snippet genuinely matches the company name (filters Poki/StackOverflow junk)."""
    query_name = re.split(r"\s*[|–—]\s*", str(company_name or ""))[0].strip() or str(company_name or "")
    clean_title = (title or "").split("|")[0].strip()
    if score_name_similarity(query_name, clean_title) >= 55.0:
        return True
    name_toks = significant_tokens(query_name)
    if not name_toks:
        return False
    blob_toks = significant_tokens(f"{clean_title} {snippet}")
    overlap = name_toks & blob_toks
    if len(name_toks) == 1:
        return len(overlap) == 1
    if len(name_toks) == 2:
        return len(overlap) >= 2 or (len(overlap) == 1 and score_name_similarity(query_name, clean_title) >= 45.0)
    return len(overlap) >= 2 and (len(overlap) / len(name_toks)) >= 0.5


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

    has_identifier = bool(evidence)  # domain or name

    # 3. City key
    known_city = str(known.get("city") or "").strip()
    cand_city = candidate_structured.get("city") or ""
    if known_city:
        if mentions_city(known_city, f"{cand_city} {text_low}"):
            evidence.append(f"city matches ({known_city})")

    # 4. Phone key (strongest identifier)
    known_phone = normalize_phone(known.get("phone"), country=known.get("country"))
    cand_phone = normalize_phone(candidate_structured.get("phone"), country=known.get("country"))
    if known_phone:
        digits = known_phone.lstrip("+")
        if (cand_phone and cand_phone == known_phone) or digits[-8:] in re.sub(r"\D", "", candidate_text):
            evidence.append("phone matches")
            has_identifier = True

    # 5. Industry key
    known_industry = str(known.get("industry") or "").strip().lower()
    if known_industry and len(known_industry) >= 4:
        tokens = [t for t in re.split(r"[\s_/&,]+", known_industry) if len(t) >= 4]
        if tokens and any(t in text_low for t in tokens):
            evidence.append(f"industry terms match ({known_industry})")

    # 6. Country key (helps sparse records that only have name + country, no city/phone)
    known_country = str(known.get("country") or "").strip().upper()
    if known_country and not known_city and not known_phone:
        country_terms = {
            "EG": (".eg", "+20", "egypt", "مصر"),
            "SA": (".sa", "+966", "saudi", "السعودية", "المملكة"),
            "AE": (".ae", "+971", "uae", "emirates", "dubai", "abu dhabi", "الإمارات", "دبي"),
            "KW": (".kw", "+965", "kuwait", "الكويت"),
        }.get(known_country, ())
        cand_phone_raw = str(candidate_structured.get("phone") or "")
        if country_terms and (
            (cand_domain and cand_domain.endswith(country_terms[0]))
            or (cand_phone_raw.startswith(country_terms[1]))
            or any(t in text_low for t in country_terms[2:])
        ):
            evidence.append(f"country matches ({known_country})")

    keys = len(evidence)
    # Location and industry alone also describe competitors in the same city.
    if not has_identifier:
        return False, 0.4 if keys else 0.0, evidence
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
    prompt = (
        "Which candidate is the official page of this company? "
        "Spelling/transliteration variants (e.g. Essawy vs Esawy, Arabic vs English) are valid if location/phone/address/industry match. "
        'Reply as JSON: {"id": integer or null, "confidence": "high"|"medium"|"low"}. '
        "Use null if unsure or clearly a different city/country.\n"
        f"Company: {company_name} ({location})\n"
        f"{hints_block}"
        f"Candidates: {json.dumps(options, ensure_ascii=False)}"
    )
    key, cached = session.cached("judge", prompt, candidates)
    parsed = cached or session.request("judge", prompt)
    index = parsed.get("id")
    if type(index) is not int or not 0 <= index < len(candidates):
        return None
    if cached is None:
        session.remember(key, {"id": index, "confidence": parsed.get("confidence")})
    return {"url": candidates[index]["url"], "confidence": parsed.get("confidence")}
