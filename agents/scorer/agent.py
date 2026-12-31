"""NeedScorerAgent orchestrator (Agent 5): eligibility gate, non-blocking DB/SearXNG, batched concurrent LLM, Glass-Box XAI."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import time
import uuid
from collections.abc import Callable
from datetime import date
from typing import Any

from dotenv import load_dotenv
from shared.tracing import AsyncOpenAI, trace_metadata
from shared.prompts import get_prompt

from agents.scorer.evidence import (
    EvidenceRegistry,
    UrlCheckResult,
    extract_domain,
    fold_text,
    normalize_country_code,
    normalize_website,
    sanitize_contact,
    scrub_pii_text,
    tokenize,
    validate_urls_async,
)
from agents.scorer.live_search import LiveSignalSearcher
from agents.scorer.prompts import (
    BATCH_EVIDENCE_FIT_PROMPT,
    BATCH_NARRATIVE_PROMPT,
    EVIDENCE_FIT_PROMPT,
    NARRATIVE_PROMPT,
)
from agents.scorer.rubric import RubricBuilder
from agents.scorer.schemas import (
    CreditSummary,
    GoldenCreditPolicy,
    NeedRubric,
    OutputLanguage,
    RunTelemetry,
    ScoreReason,
    ScoredLead,
    ScorerLeadInput,
    ScorerResponse,
    ScorerRunMeta,
    SkippedLead,
)
from agents.scorer.signals import SignalProvider, map_signal_type
from agents.scorer.silver_xai import SilverXAIEngine, attach_promotion_xai
from agents.scorer.weights import WeightProfile
from agents.scorer.xai_engine import (
    NegativeFlagAssessment,
    ProductFitAssessment,
    XAIEngine,
    score_confidence_label,
)
from shared.schemas.lead_schemas import MatchedLead
from shared.schemas.output_schemas import CompanyProfile

load_dotenv()
logger = logging.getLogger("jusoor.scorer")

_INACTIVE_MARKERS = (
    "permanently closed", "out of business", "shut down", "defunct", "liquidated",
    "ceased operations", "مغلق نهائيا", "توقفت عن العمل", "تصفيه الشركه",
)

_MIN_IDENTITY_CONFIDENCE = 0.5
_URL_IN_SIGNAL_RE = re.compile(r"https?://\S+")
_WATCHLIST_REASON = "Explicitly listed on client competitor watchlist"


def _match_competitor_watchlist(
    lead: ScorerLeadInput,
    excluded_domains: list[str] | None = None,
    excluded_competitors: list[str] | None = None,
) -> bool:
    """Return True if lead matches the client's explicit competitor exclusion watchlist."""
    if excluded_domains:
        blocked_doms = {
            d for raw in excluded_domains if (d := extract_domain(raw))
        }
        email_dom = (
            extract_domain(lead.email.partition("@")[2])
            if lead.email and "@" in lead.email
            else None
        )
        lead_dom = extract_domain(lead.domain) or extract_domain(lead.website) or email_dom
        if lead_dom and blocked_doms:
            if lead_dom in blocked_doms or any(lead_dom.endswith("." + bd) for bd in blocked_doms):
                return True
    if excluded_competitors:
        lead_name = fold_text(lead.company_name)
        padded_lead = f" {lead_name} "
        for raw_name in excluded_competitors:
            target = fold_text(raw_name)
            if not target:
                continue
            if lead_name == target or (len(target) >= 3 and f" {target} " in padded_lead):
                return True
    return False


def _strip_json_fences(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _normalize_lead(item: ScorerLeadInput | MatchedLead | dict[str, Any]) -> ScorerLeadInput:
    if isinstance(item, ScorerLeadInput):
        return item
    if isinstance(item, MatchedLead):
        return ScorerLeadInput.from_matched_lead(item)
    if isinstance(item, dict):
        if "filled" in item or "pages_read" in item or "extra" in item or "company_key" in item:
            return ScorerLeadInput.from_enriched_lead(item)
        if "known" in item or "level" in item:
            return ScorerLeadInput.from_identifier_sample(item)
        return ScorerLeadInput.model_validate(item)
    raise TypeError(f"Unsupported lead input type: {type(item).__name__}")


def _client_domains(profile: CompanyProfile) -> set[str]:
    domains: set[str] = set()
    for o in profile.offerings:
        for ev in o.evidence:
            dom = extract_domain(ev.source_url)
            if dom and not ev.source_url.startswith("user_input://"):
                domains.add(dom)
    return domains


def _check_eligibility(
    lead: ScorerLeadInput,
    *,
    client_name_folded: str = "",
    client_domains: set[str] | None = None,
) -> str | None:
    """Return skip reason if lead fails the Agent 5 eligibility gate, else None."""
    lead_name_folded = fold_text(lead.company_name)
    if client_name_folded and lead_name_folded == client_name_folded:
        return "client_self_match"
    lead_dom = (lead.domain or extract_domain(lead.website) or "").lower()
    if lead_dom and client_domains and lead_dom in client_domains:
        return "client_self_match"

    if lead.status == "not_found":
        return "not_found"
    if lead.status == "ambiguous":
        return "ambiguous_identity"
    if lead.identity_confidence is not None and lead.identity_confidence < _MIN_IDENTITY_CONFIDENCE:
        return f"low_identity_confidence ({lead.identity_confidence:.2f} < {_MIN_IDENTITY_CONFIDENCE:.2f})"
    has_desc = bool(lead.description and len(lead.description.strip()) >= 10)
    has_products = bool(lead.products)
    if not has_desc and not has_products:
        is_silver_ok = lead.tier == "silver" and bool(lead.industry) and bool(lead.phone or lead.email)
        if not is_silver_ok:
            return "missing_description_and_products"
    return None


def _match_phrase_or_token(
    blob_folded: str,
    blob_tokens: set[str],
    indicators: list[str],
    *,
    allow_stem_substring: bool = True,
) -> list[str]:
    hits: list[str] = []
    seen: set[str] = set()
    for raw in indicators:
        folded = fold_text(raw)
        if not folded or folded in seen:
            continue
        if " " in folded:
            if folded in blob_folded:
                hits.append(raw)
                seen.add(folded)
        else:
            if folded in blob_tokens:
                hits.append(raw)
                seen.add(folded)
            elif allow_stem_substring and len(folded) >= 5 and any(folded in t for t in blob_tokens):
                # One-way only (indicator stem inside lead token), e.g. 'pharmaceut' in 'pharmaceuticals'.
                hits.append(raw)
                seen.add(folded)
    return hits


def _safe_unit_float(val: Any, default: float) -> float:
    try:
        num = float(val)
        if not math.isfinite(num):
            return default
        return max(0.0, min(1.0, num))
    except (TypeError, ValueError):
        return default


def _parse_llm_fit_entry(data: dict[str, Any], base: ProductFitAssessment) -> ProductFitAssessment:
    neg = NegativeFlagAssessment(
        is_competitor=bool(data.get("is_competitor", base.negative.is_competitor)),
        is_in_house=bool(data.get("is_in_house", base.negative.is_in_house)),
        is_inactive=bool(data.get("is_inactive", base.negative.is_inactive)),
        is_non_b2b=bool(data.get("is_non_b2b", base.negative.is_non_b2b)),
        is_reseller_only=bool(data.get("is_reseller_only", base.negative.is_reseller_only)),
        incumbent_risk=bool(data.get("incumbent_risk", base.negative.incumbent_risk)),
        evidence_ids=list(base.negative.evidence_ids),
        notes=list(base.negative.notes),
    )
    llm_claims: list[dict[str, str | None]] = []
    for claim in data.get("evidence_claims") or []:
        if isinstance(claim, dict):
            llm_claims.append(
                {
                    "text": scrub_pii_text(str(claim.get("text") or "")),
                    "evidence_id": claim.get("evidence_id"),
                    "source_url": claim.get("source_url"),
                    "category": claim.get("category") or "product_fit",
                }
            )
    raw_risks = data.get("risks")
    clean_risks = (
        [scrub_pii_text(str(r)) for r in raw_risks if str(r).strip()]
        if isinstance(raw_risks, list) and raw_risks
        else list(base.risks)
    )
    return ProductFitAssessment(
        direct_offering_match=_safe_unit_float(data.get("direct_offering_match"), base.direct_offering_match),
        segment_alignment=_safe_unit_float(data.get("segment_alignment"), base.segment_alignment),
        matched_indicators=list(data.get("matched_indicators") or base.matched_indicators),
        evidence_ids=list(base.evidence_ids),
        candidate_reasons=[*llm_claims, *base.candidate_reasons],
        risks=clean_risks,
        negative=neg,
    )


def _record_usage(bucket: dict[str, int], resp: Any) -> None:
    """Safely accumulate token usage stats from an OpenAI-compatible completion response."""
    bucket["calls"] = bucket.get("calls", 0) + 1
    usage = getattr(resp, "usage", None)
    if usage is None:
        return
    p_tok = int(getattr(usage, "prompt_tokens", 0) or 0)
    c_tok = int(getattr(usage, "completion_tokens", 0) or 0)
    t_tok = int(getattr(usage, "total_tokens", 0) or (p_tok + c_tok))
    bucket["prompt_tokens"] = bucket.get("prompt_tokens", 0) + p_tok
    bucket["completion_tokens"] = bucket.get("completion_tokens", 0) + c_tok
    bucket["total_tokens"] = bucket.get("total_tokens", 0) + t_tok


def _map_url(url: str | None, results: dict[str, UrlCheckResult]) -> str | None:
    if not url:
        return None
    cleaned = str(url).strip()
    if not cleaned:
        return None
    res = results.get(cleaned)
    if res is None:
        return cleaned
    if res.status in ("ok", "repaired", "bot_blocked"):
        return res.final_url or cleaned
    return None


def _apply_url_validation(
    eligible: list[ScorerLeadInput],
    wh_signals: dict[str, list],
    live_signals: dict[str, list],
    validation_map: dict[str, UrlCheckResult],
) -> tuple[list[ScorerLeadInput], dict[str, list], dict[str, list]]:
    """Return sanitized copies of leads & signal pools with repaired URLs and dead/placeholder URLs removed."""
    cleaned_leads: list[ScorerLeadInput] = []
    for lead in eligible:
        copy = lead.model_copy(deep=True)
        raw_website = normalize_website(copy.website or copy.domain)
        if raw_website:
            mapped_ws = _map_url(raw_website, validation_map)
            copy.website = mapped_ws
        else:
            copy.website = None

        new_sources: list[str] = []
        for u in copy.source_urls:
            mu = _map_url(u, validation_map)
            if mu and mu not in new_sources:
                new_sources.append(mu)
        copy.source_urls = new_sources

        new_field_sources: dict[str, str] = {}
        for k, v in copy.field_sources.items():
            mv = _map_url(v, validation_map)
            if mv:
                new_field_sources[k] = mv
        copy.field_sources = new_field_sources

        new_ev: list = []
        for rec in copy.evidence:
            mu = _map_url(rec.source_url, validation_map)
            if mu:
                rec.source_url = mu
                new_ev.append(rec)
        copy.evidence = new_ev

        new_buying: list[str] = []
        for raw_sig in copy.buying_signals:
            m = _URL_IN_SIGNAL_RE.search(raw_sig)
            if not m:
                new_buying.append(raw_sig)
                continue
            orig_u = m.group(0).rstrip(".,);]")
            mu = _map_url(orig_u, validation_map)
            if mu:
                new_buying.append(raw_sig.replace(orig_u, mu, 1))
        copy.buying_signals = new_buying

        cleaned_leads.append(copy)

    def _clean_sig_map(sig_map: dict[str, list]) -> dict[str, list]:
        out: dict[str, list] = {}
        for cid, sigs in sig_map.items():
            kept = []
            for rec in sigs:
                mu = _map_url(rec.source_url, validation_map)
                if mu:
                    rc = rec.model_copy(deep=True)
                    rc.source_url = mu
                    kept.append(rc)
            out[cid] = kept
        return out

    return cleaned_leads, _clean_sig_map(wh_signals), _clean_sig_map(live_signals)


class NeedScorerAgent:
    """Agent 5 (Need Scorer): intrinsic Glass-Box XAI ranking over PostgreSQL signals & verified evidence."""

    def __init__(
        self,
        *,
        weights: WeightProfile | None = None,
        signal_provider: SignalProvider | None = None,
        live_searcher: LiveSignalSearcher | None = None,
        model: str | None = None,
        api_key: str | None = None,
        reference_date: date | None = None,
        max_concurrency: int = 4,
        llm_batch_size: int = 8,
        live_search_top_k: int = 25,
        cost_per_1m_input_usd: float = 0.0,
        cost_per_1m_output_usd: float = 0.0,
        url_fetcher: Callable[[str], tuple[int, str, str]] | None = None,
    ):
        self.weights = weights or WeightProfile()
        self.signal_provider = signal_provider
        self.live_searcher = live_searcher
        self.model = model or os.getenv("SCORER_MODEL") or os.getenv("LEADS_MODEL") or "openrouter/free"
        self.api_key = api_key if api_key is not None else os.getenv("OPENROUTER_API_KEY", "")
        self.reference_date = reference_date
        self.max_concurrency = max(1, int(max_concurrency))
        self.llm_batch_size = max(1, int(llm_batch_size))
        self.live_search_top_k = max(1, int(live_search_top_k))
        self.cost_per_1m_input_usd = max(0.0, float(cost_per_1m_input_usd))
        self.cost_per_1m_output_usd = max(0.0, float(cost_per_1m_output_usd))
        self.url_fetcher = url_fetcher
        self.rubric_builder = RubricBuilder(model=self.model, api_key=self.api_key)
        self.xai_engine = XAIEngine(weights=self.weights)
        self.silver_xai_engine = SilverXAIEngine()
        self._client: AsyncOpenAI | None = None

    def _get_client(self) -> AsyncOpenAI | None:
        if not self.api_key:
            return None
        if self._client is None:
            self._client = AsyncOpenAI(
                api_key=self.api_key,
                base_url=os.getenv("OPENROUTER_BASE_URL") or "https://openrouter.ai/api/v1",
                timeout=35.0,
            )
        return self._client

    def _populate_registry(
        self,
        lead: ScorerLeadInput,
        warehouse_signals: list,
        live_signals: list,
    ) -> EvidenceRegistry:
        registry = EvidenceRegistry(
            reference_date=self.reference_date,
            half_life_months=self.weights.half_life_months,
            unknown_factor=self.weights.unknown_date_factor,
            min_factor=self.weights.min_recency_factor,
            max_age_months=self.weights.max_signal_age_months,
        )

        for url in lead.source_urls:
            registry.add_verified_url(url)
        website_url = normalize_website(lead.website or lead.domain)
        if website_url:
            registry.add_verified_url(website_url)

        for rec in lead.evidence:
            registry.register_record(rec)

        primary_desc_url = (
            lead.field_sources.get("description")
            or (lead.source_urls[0] if lead.source_urls else None)
            or website_url
        )
        if lead.description and primary_desc_url:
            registry.register(
                signal_type="product_fit",
                claim=lead.description[:280],
                source_url=primary_desc_url,
                snippet=lead.description[:300],
                source_name="lead_description",
                trust_weight=0.9,
            )
        if lead.products and primary_desc_url:
            registry.register(
                signal_type="product_fit",
                claim="Products: " + ", ".join(lead.products[:8]),
                source_url=primary_desc_url,
                snippet=", ".join(lead.products[:12]),
                source_name="lead_products",
                trust_weight=0.92,
            )
        if lead.tier == "silver" and not lead.description and primary_desc_url:
            claim_text = " — ".join(p for p in (lead.company_name, lead.industry) if p)
            registry.register(
                signal_type="product_fit",
                claim=f"Silver+ directory match: {claim_text}"[:280],
                source_url=primary_desc_url,
                snippet=claim_text[:300],
                source_name="silver_directory",
                trust_weight=0.75,
            )

        for sig in warehouse_signals:
            registry.register_record(sig)
        for sig in live_signals:
            registry.register_record(sig)

        for raw_sig in lead.buying_signals:
            m = _URL_IN_SIGNAL_RE.search(raw_sig)
            if m:
                sig_url = m.group(0).rstrip(".,);]")
                sig_text = raw_sig.replace(m.group(0), "").strip(" :-|")
                registry.register(
                    signal_type=map_signal_type("", sig_text),
                    claim=sig_text or raw_sig,
                    source_url=sig_url,
                    snippet=sig_text[:300],
                    source_name="lead_buying_signal",
                    trust_weight=0.75,
                )

        return registry

    def _assess_offline(
        self,
        lead: ScorerLeadInput,
        rubric: NeedRubric,
        registry: EvidenceRegistry,
        profile: CompanyProfile | None = None,
    ) -> ProductFitAssessment:
        desc_text = " ".join(
            [
                lead.company_name,
                lead.industry or "",
                lead.description or "",
                " ".join(lead.products),
            ]
        )
        blob_folded = fold_text(desc_text)
        blob_tokens = tokenize(desc_text, min_len=2)

        ev_text = fold_text(" ".join(r.claim + " " + r.snippet for r in registry.records()))
        ev_tokens = tokenize(ev_text, min_len=2)

        product_hits = _match_phrase_or_token(blob_folded, blob_tokens, rubric.positive_product_indicators)
        if len(product_hits) >= 4:
            direct_ratio = 1.0
        elif len(product_hits) == 3:
            direct_ratio = 0.88
        elif len(product_hits) == 2:
            direct_ratio = 0.72
        elif len(product_hits) == 1:
            direct_ratio = 0.45
        else:
            direct_ratio = 0.1

        # Segment alignment from industry + description + products against target_segments
        seg_hits: list[str] = []
        ind_seg_hits: list[str] = []
        ind_folded = fold_text(lead.industry or "")
        ind_tokens = tokenize(lead.industry or "", min_len=3)
        for seg in rubric.target_segments:
            seg_toks = [
                t for t in tokenize(seg, min_len=4)
                if t not in {"manufacturers", "manufacturer", "companies", "company", "sector", "industry", "industrial"}
            ]
            if not seg_toks:
                continue
            in_ind = any(
                (tok in ind_folded) or (len(tok) >= 5 and any(tok[:5] in it for it in ind_tokens))
                for tok in seg_toks
            )
            in_blob = any(
                (tok in blob_folded) or (len(tok) >= 5 and any(tok[:5] in bt for bt in blob_tokens))
                for tok in seg_toks
            )
            if in_ind:
                ind_seg_hits.append(seg)
            if in_ind or in_blob:
                seg_hits.append(seg)

        if seg_hits:
            seg_ratio = min(1.0, 0.7 + 0.15 * (len(seg_hits) - 1))
        elif product_hits:
            seg_ratio = 0.55
        else:
            seg_ratio = 0.15

        if lead.tier == "silver" and not lead.description and not lead.products and seg_hits:
            direct_ratio = max(direct_ratio, 0.55)

        # Universal profile-driven negative-signal detection
        neg = NegativeFlagAssessment()
        combined_folded = f"{blob_folded} {ev_text}".strip()
        combined_tokens = blob_tokens | ev_tokens

        competitor_hits = _match_phrase_or_token(
            blob_folded, blob_tokens, rubric.competitor_indicators, allow_stem_substring=False
        )
        in_house_hits = _match_phrase_or_token(
            combined_folded, combined_tokens, rubric.in_house_indicators, allow_stem_substring=False
        )

        client_domains_folded: list[str] = []
        if profile is not None:
            client_domains_folded = [
                fold_text(d)
                for d in [profile.primary_domain, *profile.secondary_domains]
                if fold_text(d)
            ]

        # Industry directly matches client's own domain (and is NOT one of the client's target buyer segments)
        same_domain_industry = bool(
            ind_folded
            and client_domains_folded
            and any(cd == ind_folded or cd in ind_folded or ind_folded in cd for cd in client_domains_folded)
            and not ind_seg_hits
        )
        # Explicit rival production phrases (e.g. 'plastic packaging manufacturer', 'blow molding', 'software house')
        rival_phrase_hits = [h for h in competitor_hits if " " in fold_text(h) and fold_text(h) not in client_domains_folded]

        if same_domain_industry or (competitor_hits and not ind_seg_hits and any(fold_text(h) in ind_folded for h in competitor_hits)) or (
            rival_phrase_hits and (not ind_seg_hits or in_house_hits)
        ):
            neg.is_competitor = True
            matched_comp = competitor_hits[:3] or ([lead.industry] if lead.industry else ["same domain"])
            neg.notes.append(f"Competitor overlap detected: {', '.join(str(x) for x in matched_comp)}")

        if in_house_hits and not neg.is_competitor:
            neg.is_in_house = True
            neg.notes.append(f"In-house production indicator: {', '.join(in_house_hits[:2])}")
        elif in_house_hits and neg.is_competitor:
            # Keep competitor as the primary disqualifier; record note for transparency
            neg.notes.append(f"In-house/manufacturing line indicator: {', '.join(in_house_hits[:2])}")

        if any(fold_text(m) in combined_folded for m in _INACTIVE_MARKERS):
            neg.is_inactive = True
            neg.notes.append("Closed or inactive status marker detected")

        non_b2b_hits = _match_phrase_or_token(
            fold_text(f"{lead.company_name} {lead.industry or ''}"),
            tokenize(f"{lead.company_name} {lead.industry or ''}", min_len=2),
            rubric.non_b2b_indicators,
            allow_stem_substring=False,
        )
        if non_b2b_hits and not neg.is_competitor and not ind_seg_hits:
            if not any(w in ind_folded for w in ("manufactur", "factory", "industr", "مصنع", "صناع")):
                neg.is_non_b2b = True
                neg.notes.append(f"Consumer/non-B2B category: {', '.join(non_b2b_hits[:2])}")

        reseller_hits = _match_phrase_or_token(
            blob_folded, blob_tokens, rubric.reseller_indicators, allow_stem_substring=False
        )
        if reseller_hits:
            neg.is_reseller_only = True
            neg.notes.append(f"Reseller-only indicator: {', '.join(reseller_hits[:2])}")

        candidate_reasons: list[dict[str, str | None]] = []
        fit_ev_ids: list[str] = []
        for rec in registry.records():
            if rec.signal_type == "product_fit":
                fit_ev_ids.append(rec.evidence_id)
                candidate_reasons.append(
                    {
                        "text": rec.claim,
                        "evidence_id": rec.evidence_id,
                        "source_url": rec.source_url,
                        "date": rec.observed_date,
                        "category": "product_fit",
                    }
                )
            elif rec.signal_type == "negative":
                neg.is_inactive = neg.is_inactive or any(fold_text(m) in fold_text(rec.claim) for m in _INACTIVE_MARKERS)
                neg.evidence_ids.append(rec.evidence_id)
                candidate_reasons.append(
                    {
                        "text": rec.claim,
                        "evidence_id": rec.evidence_id,
                        "source_url": rec.source_url,
                        "date": rec.observed_date,
                        "category": "negative",
                    }
                )
            else:
                if rec.recency_weight <= 0.0:
                    continue
                candidate_reasons.append(
                    {
                        "text": rec.claim,
                        "evidence_id": rec.evidence_id,
                        "source_url": rec.source_url,
                        "date": rec.observed_date,
                        "category": rec.signal_type,
                    }
                )

        risks: list[str] = [scrub_pii_text(n) for n in neg.notes]
        if lead.tier == "silver":
            risks.append(
                "سجل فضي (بيانات جزئية) — تمت المطابقة عبر النشاط واسم الشركة؛ الوصف غير متاح بعد"
                if rubric.output_language == "ar"
                else "Partial Silver record — matched by industry & company name; description not yet enriched"
            )
        if rubric.scale_tier == "enterprise" and not lead.company_size:
            risks.append(
                "حجم الطلب المحتمل غير مؤكد بعد (غير مؤكد)"
                if rubric.output_language == "ar"
                else "Purchase volume compatibility not yet confirmed (unconfirmed)"
            )
        if not any(r.signal_type not in ("product_fit", "negative") and r.recency_weight > 0.0 for r in registry.records()):
            risks.append(
                "قد يعمل مع مورد حالي (غير مؤكد)"
                if rubric.output_language == "ar"
                else "May already work with an incumbent supplier (unconfirmed)"
            )

        return ProductFitAssessment(
            direct_offering_match=direct_ratio,
            segment_alignment=seg_ratio,
            matched_indicators=[*product_hits[:6], *seg_hits[:3]],
            evidence_ids=fit_ev_ids,
            candidate_reasons=candidate_reasons,
            risks=risks,
            negative=neg,
        )

    async def _assess_single_with_llm(
        self,
        lead: ScorerLeadInput,
        rubric: NeedRubric,
        registry: EvidenceRegistry,
        base: ProductFitAssessment,
        usage_bucket: dict[str, int] | None = None,
    ) -> ProductFitAssessment:
        client = self._get_client()
        if client is None:
            return base
        try:
            payload = {
                "output_language": rubric.output_language,
                "rubric": rubric.model_dump(mode="json"),
                "lead": {
                    "company_name": lead.company_name,
                    "country": lead.country,
                    "city": lead.city,
                    "industry": lead.industry,
                    "description": lead.description,
                    "products": lead.products,
                    "company_size": lead.company_size,
                },
                "evidence_pool": [r.model_dump(mode="json") for r in registry.records()],
            }
            system_prompt = get_prompt("jusoor/scorer/evidence-fit", EVIDENCE_FIT_PROMPT)
            resp = await client.chat.completions.create(
                name="analyze-lead-evidence",
                metadata=trace_metadata(),
                **system_prompt.trace_kwargs,
                model=self.model,
                temperature=0,
                response_format={"type": "json_object"},
                messages=[
                    {"role": "system", "content": system_prompt.text},
                    {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
                ],
            )
            if usage_bucket is not None:
                _record_usage(usage_bucket, resp)
            data = json.loads(_strip_json_fences(resp.choices[0].message.content or ""))
            return _parse_llm_fit_entry(data, base)
        except Exception as exc:
            logger.warning("LLM fit assessment failed for %s (%s); using offline assessment.", lead.company_name, exc)
            return base

    async def _assess_batch_with_llm(
        self,
        batch: list[tuple[ScorerLeadInput, EvidenceRegistry, ProductFitAssessment]],
        rubric: NeedRubric,
        semaphore: asyncio.Semaphore,
        usage_bucket: dict[str, int] | None = None,
    ) -> dict[str, ProductFitAssessment]:
        client = self._get_client()
        if client is None or not batch:
            return {lead.company_id: base for lead, _, base in batch}

        async with semaphore:
            if len(batch) == 1:
                lead, reg, base = batch[0]
                return {lead.company_id: await self._assess_single_with_llm(lead, rubric, reg, base, usage_bucket)}
            try:
                payload = {
                    "output_language": rubric.output_language,
                    "rubric": rubric.model_dump(mode="json"),
                    "leads": [
                        {
                            "company_id": lead.company_id,
                            "company_name": lead.company_name,
                            "country": lead.country,
                            "city": lead.city,
                            "industry": lead.industry,
                            "description": lead.description,
                            "products": lead.products,
                            "company_size": lead.company_size,
                            "evidence_pool": [r.model_dump(mode="json") for r in reg.records()],
                        }
                        for lead, reg, _ in batch
                    ],
                }
                system_prompt = get_prompt("jusoor/scorer/batch-evidence-fit", BATCH_EVIDENCE_FIT_PROMPT)
                resp = await client.chat.completions.create(
                    name="score-lead-batch",
                    metadata=trace_metadata(),
                    **system_prompt.trace_kwargs,
                    model=self.model,
                    temperature=0,
                    response_format={"type": "json_object"},
                    messages=[
                        {"role": "system", "content": system_prompt.text},
                        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
                    ],
                )
                if usage_bucket is not None:
                    _record_usage(usage_bucket, resp)
                parsed = json.loads(_strip_json_fences(resp.choices[0].message.content or ""))
                results_by_id = {
                    str(item.get("company_id")): item
                    for item in (parsed.get("results") or [])
                    if isinstance(item, dict) and item.get("company_id") is not None
                }
                out: dict[str, ProductFitAssessment] = {}
                for lead, _, base in batch:
                    entry = results_by_id.get(lead.company_id)
                    out[lead.company_id] = _parse_llm_fit_entry(entry, base) if entry is not None else base
                return out
            except Exception as exc:
                logger.warning("LLM batch fit assessment failed (%s); falling back to offline assessments.", exc)
                return {lead.company_id: base for lead, _, base in batch}

    def _build_narrative_offline(
        self,
        lead: ScorerLeadInput,
        rubric: NeedRubric,
        reasons: list[ScoreReason],
    ) -> tuple[str, str]:
        lang = rubric.output_language
        timing_reasons = [
            r for r in reasons if r.category not in ("product_fit", "negative", "size")
        ]
        if timing_reasons:
            top = timing_reasons[0]
            date_suffix = f" ({top.date})" if top.date else ""
            why_now = scrub_pii_text(f"{top.text}{date_suffix}")
        elif lang == "ar":
            why_now = "لا توجد إشارة توقيت حديثة موثقة بعد؛ الترتيب مبني على ملاءمة المنتج والبيانات المتاحة."
        else:
            why_now = "No recent timing signal verified yet; ranked on product fit and verified company data."

        pitch_angle = ""
        ind_folded = fold_text(f"{lead.industry or ''} {lead.description or ''}")
        for seg, pitch in rubric.offering_pitch_map.items():
            if any(tok in ind_folded for tok in tokenize(seg, min_len=4)):
                pitch_angle = pitch
                break
        if not pitch_angle:
            pitch_angle = next(iter(rubric.offering_pitch_map.values()), rubric.ideal_buyer_summary)
        return why_now, scrub_pii_text(pitch_angle)

    async def _build_narratives_batch(
        self,
        batch: list[tuple[ScorerLeadInput, list[ScoreReason], dict[str, float], tuple[str, str]]],
        rubric: NeedRubric,
        *,
        use_llm: bool,
        semaphore: asyncio.Semaphore,
        usage_bucket: dict[str, int] | None = None,
    ) -> dict[str, tuple[str, str]]:
        client = self._get_client() if use_llm else None
        if client is None or not batch:
            return {lead.company_id: fallback for lead, _, _, fallback in batch}

        async with semaphore:
            if len(batch) == 1:
                lead, reasons, breakdown_dict, (fb_why, fb_pitch) = batch[0]
                try:
                    system_prompt = get_prompt("jusoor/scorer/narrative", NARRATIVE_PROMPT)
                    resp = await client.chat.completions.create(
                        name="explain-lead-score",
                        metadata=trace_metadata(),
                        **system_prompt.trace_kwargs,
                        model=self.model,
                        temperature=0,
                        response_format={"type": "json_object"},
                        messages=[
                            {"role": "system", "content": system_prompt.text},
                            {
                                "role": "user",
                                "content": json.dumps(
                                    {
                                        "output_language": rubric.output_language,
                                        "company_name": lead.company_name,
                                        "client_company": rubric.client_company,
                                        "offering_pitch_map": rubric.offering_pitch_map,
                                        "breakdown": breakdown_dict,
                                        "verified_reasons": [r.model_dump(mode="json") for r in reasons[:6]],
                                    },
                                    ensure_ascii=False,
                                ),
                            },
                        ],
                    )
                    if usage_bucket is not None:
                        _record_usage(usage_bucket, resp)
                    data = json.loads(_strip_json_fences(resp.choices[0].message.content or ""))
                    return {
                        lead.company_id: (
                            scrub_pii_text(str(data.get("why_now") or fb_why)) or fb_why,
                            scrub_pii_text(str(data.get("pitch_angle") or fb_pitch)) or fb_pitch,
                        )
                    }
                except Exception as exc:
                    logger.warning("LLM narrative failed for %s (%s); using offline narrative.", lead.company_name, exc)
                    return {lead.company_id: (fb_why, fb_pitch)}

            try:
                payload = {
                    "output_language": rubric.output_language,
                    "client_company": rubric.client_company,
                    "offering_pitch_map": rubric.offering_pitch_map,
                    "leads": [
                        {
                            "company_id": lead.company_id,
                            "company_name": lead.company_name,
                            "breakdown": breakdown_dict,
                            "verified_reasons": [r.model_dump(mode="json") for r in reasons[:6]],
                        }
                        for lead, reasons, breakdown_dict, _ in batch
                    ],
                }
                system_prompt = get_prompt("jusoor/scorer/batch-narrative", BATCH_NARRATIVE_PROMPT)
                resp = await client.chat.completions.create(
                    name="explain-lead-score-batch",
                    metadata=trace_metadata(),
                    **system_prompt.trace_kwargs,
                    model=self.model,
                    temperature=0,
                    response_format={"type": "json_object"},
                    messages=[
                        {"role": "system", "content": system_prompt.text},
                        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
                    ],
                )
                if usage_bucket is not None:
                    _record_usage(usage_bucket, resp)
                parsed = json.loads(_strip_json_fences(resp.choices[0].message.content or ""))
                by_id = {
                    str(item.get("company_id")): item
                    for item in (parsed.get("results") or [])
                    if isinstance(item, dict) and item.get("company_id") is not None
                }
                out: dict[str, tuple[str, str]] = {}
                for lead, _, _, (fb_why, fb_pitch) in batch:
                    entry = by_id.get(lead.company_id)
                    if entry is not None:
                        w_txt = scrub_pii_text(str(entry.get("why_now") or fb_why)) or fb_why
                        p_txt = scrub_pii_text(str(entry.get("pitch_angle") or fb_pitch)) or fb_pitch
                        out[lead.company_id] = (w_txt, p_txt)
                    else:
                        out[lead.company_id] = (fb_why, fb_pitch)
                return out
            except Exception as exc:
                logger.warning("LLM batch narrative failed (%s); falling back to offline narratives.", exc)
                return {lead.company_id: fallback for lead, _, _, fallback in batch}

    async def score(
        self,
        profile: CompanyProfile,
        leads: list[ScorerLeadInput | MatchedLead | dict[str, Any]],
        *,
        use_llm: bool = True,
        output_language: OutputLanguage | None = None,
        enable_live_search: bool = False,
        validate_urls: bool = False,
        credit_policy: GoldenCreditPolicy | None = None,
        run_id: str | None = None,
        rubric: NeedRubric | None = None,
        excluded_domains: list[str] | None = None,
        excluded_competitors: list[str] | None = None,
    ) -> ScorerResponse:
        """Score, filter, explain, and rank leads against a client `CompanyProfile`. `rubric`: one made before."""
        started = time.perf_counter()
        policy = credit_policy or GoldenCreditPolicy()
        usage_bucket: dict[str, int] = {
            "calls": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        }

        effective_llm = bool(use_llm and self._get_client() is not None)
        if rubric is None:
            rubric = await self.rubric_builder.build(
                profile,
                use_llm=effective_llm,
                output_language=output_language,
            )
            for k in ("calls", "prompt_tokens", "completion_tokens", "total_tokens"):
                usage_bucket[k] += self.rubric_builder.last_usage.get(k, 0)

        normalized = [_normalize_lead(item) for item in leads]
        eligible: list[ScorerLeadInput] = []
        skipped: list[SkippedLead] = []

        client_name_folded = fold_text(profile.company_name)
        client_doms = _client_domains(profile)
        seen_ids: set[str] = set()
        seen_dom_cc: set[tuple[str, str]] = set()

        for lead in normalized:
            reason = _check_eligibility(
                lead,
                client_name_folded=client_name_folded,
                client_domains=client_doms,
            )
            if reason is not None:
                skipped.append(
                    SkippedLead(
                        company_id=lead.company_id,
                        company_name=lead.company_name,
                        status=lead.status,
                        reason=reason,
                    )
                )
                continue

            lead_dom = (lead.domain or extract_domain(lead.website) or "").lower()
            lead_cc = normalize_country_code(lead.country)
            dom_key = (lead_dom, lead_cc) if lead_dom else None
            if (lead.company_id and lead.company_id in seen_ids) or (dom_key and dom_key in seen_dom_cc):
                skipped.append(
                    SkippedLead(
                        company_id=lead.company_id,
                        company_name=lead.company_name,
                        status=lead.status,
                        reason="duplicate_lead",
                    )
                )
                continue

            # Golden-only fast-track filter (Agent 3 golden leads / Agent 4 enriched leads)
            if policy.golden_only:
                is_golden = lead.tier == "golden"
                is_enriched = policy.allow_enriched and lead.status == "enriched" and lead.tier not in ("silver", "bronze")
                if not (is_golden or is_enriched):
                    skipped.append(
                        SkippedLead(
                            company_id=lead.company_id,
                            company_name=lead.company_name,
                            status=lead.status,
                            reason="non_golden_tier",
                        )
                    )
                    continue

            if lead.company_id:
                seen_ids.add(lead.company_id)
            if dom_key:
                seen_dom_cc.add(dom_key)
            eligible.append(lead)

        # Enforce golden credit budget (prioritize golden tier first, then enriched, silver, bronze)
        credits_used = 0
        if policy.max_credits is not None and eligible:
            def _tier_priority(l: ScorerLeadInput) -> tuple[int, int]:
                if l.tier == "golden":
                    return (0, 0)
                if l.status == "enriched":
                    return (1, 0)
                if l.tier == "silver":
                    return (2, 0)
                if l.tier == "bronze":
                    return (3, 0)
                return (4, 0)

            ordered = sorted(enumerate(eligible), key=lambda pair: (_tier_priority(pair[1]), pair[0]))
            kept: list[ScorerLeadInput] = []
            for _, lead in ordered:
                if credits_used + policy.credit_cost_per_lead <= policy.max_credits:
                    kept.append(lead)
                    credits_used += policy.credit_cost_per_lead
                else:
                    skipped.append(
                        SkippedLead(
                            company_id=lead.company_id,
                            company_name=lead.company_name,
                            status=lead.status,
                            reason="insufficient_golden_credits",
                        )
                    )
            eligible = kept
        else:
            credits_used = len(eligible) * policy.credit_cost_per_lead

        golden_leads_scored = sum(1 for l in eligible if l.tier == "golden")
        credit_summary = CreditSummary(
            golden_only=policy.golden_only,
            allocated=policy.max_credits,
            used=credits_used,
            remaining=(policy.max_credits - credits_used) if policy.max_credits is not None else None,
            cost_per_lead=policy.credit_cost_per_lead,
            golden_leads_scored=golden_leads_scored,
        )

        # Fetch historical PostgreSQL signals AND collector source_urls off the event loop (single thread for DB connection safety)
        wh_signals: dict[str, list] = {}
        wh_sources: dict[str, list[str]] = {}
        if self.signal_provider is not None and eligible:
            keys = [l.company_id for l in eligible]
            provider = self.signal_provider

            def _fetch_db_bundle() -> tuple[dict[str, list], dict[str, list[str]]]:
                sigs = provider.fetch_signals(keys)
                srcs = provider.fetch_company_sources(keys) if hasattr(provider, "fetch_company_sources") else {}  # type: ignore[attr-defined]
                return sigs, srcs

            wh_signals, wh_sources = await asyncio.to_thread(_fetch_db_bundle)

        # Hydrate missing lead source_urls from Postgres `analytics.company_sources`
        for lead in eligible:
            for extra_url in wh_sources.get(lead.company_id, []):
                if extra_url and extra_url not in lead.source_urls:
                    lead.source_urls.append(extra_url)

        # Pre-compute explicit competitor watchlist exclusions BEFORE live search & LLM phases
        watchlisted_ids: set[str] = set()
        if excluded_domains or excluded_competitors:
            for lead in eligible:
                if _match_competitor_watchlist(lead, excluded_domains, excluded_competitors):
                    watchlisted_ids.add(lead.company_id)

        # Fast offline pre-screen to prioritize live SearXNG search on top non-competitor buyers
        live_signals_by_id: dict[str, list] = {}
        if enable_live_search and self.live_searcher is not None and eligible:
            self.live_searcher.reset_budget()
            prelim_order: list[tuple[float, ScorerLeadInput]] = []
            for lead in eligible:
                if lead.company_id in watchlisted_ids:
                    continue
                tmp_reg = self._populate_registry(lead, wh_signals.get(lead.company_id, []), [])
                tmp_fit = self._assess_offline(lead, rubric, tmp_reg, profile=profile)
                if tmp_fit.negative.is_competitor or tmp_fit.negative.is_inactive or tmp_fit.negative.is_non_b2b:
                    continue
                prelim_score = (
                    tmp_fit.direct_offering_match * self.weights.direct_offering_match_weight
                    + tmp_fit.segment_alignment * self.weights.segment_alignment_weight
                )
                prelim_order.append((prelim_score, lead))
            prelim_order.sort(key=lambda pair: pair[0], reverse=True)
            shortlist = [lead for _, lead in prelim_order[: self.live_search_top_k]]
            search_results = await asyncio.gather(
                *(self.live_searcher.search_lead_async(lead) for lead in shortlist)
            )
            for lead, found_sigs in zip(shortlist, search_results):
                live_signals_by_id[lead.company_id] = found_sigs

        # Optional live URL validation & safe repair (off by default for fast deterministic offline tests)
        url_stats = {"checked": 0, "valid": 0, "repaired": 0, "bot_blocked": 0, "dropped": 0}
        if validate_urls and eligible:
            urls_to_check: list[str] = []
            for lead in eligible:
                ws = normalize_website(lead.website or lead.domain)
                if ws:
                    urls_to_check.append(ws)
                urls_to_check.extend(lead.source_urls)
                urls_to_check.extend(lead.field_sources.values())
                urls_to_check.extend(rec.source_url for rec in lead.evidence)
                for raw_sig in lead.buying_signals:
                    m = _URL_IN_SIGNAL_RE.search(raw_sig)
                    if m:
                        urls_to_check.append(m.group(0).rstrip(".,);]"))
            for sig_list in wh_signals.values():
                urls_to_check.extend(rec.source_url for rec in sig_list)
            for sig_list in live_signals_by_id.values():
                urls_to_check.extend(rec.source_url for rec in sig_list)

            validation_map = await validate_urls_async(urls_to_check, fetcher=self.url_fetcher)
            url_stats["checked"] = len(validation_map)
            for res in validation_map.values():
                if res.status == "ok":
                    url_stats["valid"] += 1
                elif res.status == "repaired":
                    url_stats["repaired"] += 1
                elif res.status == "bot_blocked":
                    url_stats["bot_blocked"] += 1
                else:
                    url_stats["dropped"] += 1
            eligible, wh_signals, live_signals_by_id = _apply_url_validation(
                eligible, wh_signals, live_signals_by_id, validation_map
            )

        # Build final registries, contacts, and offline base fit assessments
        registries: dict[str, EvidenceRegistry] = {}
        contacts: dict[str, Any] = {}
        base_fits: dict[str, ProductFitAssessment] = {}
        for lead in eligible:
            reg = self._populate_registry(
                lead,
                wh_signals.get(lead.company_id, []),
                live_signals_by_id.get(lead.company_id, []),
            )
            registries[lead.company_id] = reg
            contacts[lead.company_id] = sanitize_contact(
                phone=lead.phone,
                email=lead.email,
                website=lead.website if validate_urls else (lead.website or lead.domain),
                country=lead.country,
            )
            base_fits[lead.company_id] = self._assess_offline(lead, rubric, reg, profile=profile)

        # Phase A: Batched concurrent LLM fit assessments (when use_llm=True; skip watchlisted leads)
        sem = asyncio.Semaphore(self.max_concurrency)
        final_fits: dict[str, ProductFitAssessment] = dict(base_fits)
        non_watchlisted = [lead for lead in eligible if lead.company_id not in watchlisted_ids]
        if effective_llm and non_watchlisted:
            fit_batches = [
                [
                    (lead, registries[lead.company_id], base_fits[lead.company_id])
                    for lead in non_watchlisted[i : i + self.llm_batch_size]
                ]
                for i in range(0, len(non_watchlisted), self.llm_batch_size)
            ]
            batch_maps = await asyncio.gather(
                *(self._assess_batch_with_llm(b, rubric, sem, usage_bucket) for b in fit_batches)
            )
            for bm in batch_maps:
                final_fits.update(bm)

        # Enforce client competitor watchlist deterministically
        for cid in watchlisted_ids:
            fit = final_fits[cid]
            fit.negative.is_competitor = True
            if _WATCHLIST_REASON not in fit.negative.notes:
                fit.negative.notes.append(_WATCHLIST_REASON)
            if _WATCHLIST_REASON not in fit.risks:
                fit.risks.insert(0, _WATCHLIST_REASON)

        # Phase B: Deterministic Glass-Box XAI scoring & Faithfulness Gate in Python
        eval_outputs: dict[str, tuple[Any, Any, list[ScoreReason], tuple[str, str]]] = {}
        for lead in eligible:
            cid = lead.company_id
            contact = contacts[cid]
            fit = final_fits[cid]
            if lead.tier == "silver":
                breakdown, xai, verified_reasons = self.silver_xai_engine.evaluate(
                    lead=lead,
                    rubric=rubric,
                    registry=registries[cid],
                    fit=fit,
                    has_valid_phone=bool(contact.phone),
                    has_valid_email=bool(contact.email),
                    has_valid_website=bool(contact.website),
                )
            else:
                breakdown, xai, verified_reasons = self.xai_engine.evaluate(
                    lead=lead,
                    rubric=rubric,
                    registry=registries[cid],
                    fit=fit,
                    has_valid_phone=bool(contact.phone),
                    has_valid_email=bool(contact.email),
                    has_valid_website=bool(contact.website),
                )
                attach_promotion_xai(
                    lead=lead,
                    breakdown=breakdown,
                    xai=xai,
                    registry=registries[cid],
                    weights=self.weights,
                    lang=rubric.output_language,
                    lead_tier="gold",
                    estimated_scale=lead.estimated_scale,
                )
            if cid in watchlisted_ids:
                xai.final_score = 0
                xai.counterfactuals = []
                if xai.promotion is not None:
                    xai.promotion.score_without_signals = 0
                    xai.promotion.band_without_signals = "later"
                    xai.promotion.band_lifted_by_signals = False
                if _WATCHLIST_REASON not in xai.top_negative_drivers:
                    xai.top_negative_drivers.insert(0, _WATCHLIST_REASON)
                if not any(r.text == _WATCHLIST_REASON for r in verified_reasons):
                    verified_reasons.insert(
                        0,
                        ScoreReason(
                            text=_WATCHLIST_REASON,
                            evidence_id="watchlist",
                            source_url="user_input://competitor_watchlist",
                            category="negative",
                        ),
                    )
                offline_narr = (_WATCHLIST_REASON, "")
            else:
                offline_narr = self._build_narrative_offline(lead, rubric, verified_reasons)
            eval_outputs[cid] = (breakdown, xai, verified_reasons, offline_narr)

        # Phase C: Batched concurrent LLM narratives strictly conditioned on verified XAI results (skip watchlisted)
        narratives: dict[str, tuple[str, str]] = {
            lead.company_id: eval_outputs[lead.company_id][3] for lead in eligible
        }
        if effective_llm and non_watchlisted:
            narr_batches = [
                [
                    (
                        lead,
                        eval_outputs[lead.company_id][2],
                        eval_outputs[lead.company_id][0].model_dump(),
                        eval_outputs[lead.company_id][3],
                    )
                    for lead in non_watchlisted[i : i + self.llm_batch_size]
                ]
                for i in range(0, len(non_watchlisted), self.llm_batch_size)
            ]
            narr_maps = await asyncio.gather(
                *(self._build_narratives_batch(b, rubric, use_llm=True, semaphore=sem, usage_bucket=usage_bucket) for b in narr_batches)
            )
            for nm in narr_maps:
                narratives.update(nm)

        scored_leads: list[ScoredLead] = []
        for lead in eligible:
            cid = lead.company_id
            breakdown, xai, verified_reasons, _ = eval_outputs[cid]
            why_now, pitch_angle = narratives[cid]
            band_weights = self.silver_xai_engine.weights if lead.tier == "silver" else self.weights
            scored_leads.append(
                ScoredLead(
                    rank=0,
                    company_id=cid,
                    company_name=lead.company_name,
                    need_score=xai.final_score,
                    band=band_weights.band_for(xai.final_score),
                    score_confidence=score_confidence_label(xai.confidence_score),
                    breakdown=breakdown,
                    why_now=why_now,
                    reasons=verified_reasons,
                    pitch_angle=pitch_angle,
                    contact=contacts[cid],
                    risks=final_fits[cid].risks,
                    xai=xai,
                )
            )

        # Deterministic ranking: need_score DESC, confidence DESC, product_fit DESC, name ASC
        scored_leads.sort(
            key=lambda item: (
                -item.need_score,
                -item.xai.confidence_score,
                -item.breakdown.product_fit,
                item.company_name.lower(),
            )
        )
        for idx, item in enumerate(scored_leads, start=1):
            item.rank = idx

        self.xai_engine.attach_contrastive_notes(scored_leads, lang=rubric.output_language)

        duration_s = round(time.perf_counter() - started, 4)
        scored_count = len(scored_leads)
        sx_queries = int(getattr(self.live_searcher, "queries_sent", 0)) if (enable_live_search and self.live_searcher is not None) else 0
        sx_hits = int(getattr(self.live_searcher, "cache_hits", 0)) if (enable_live_search and self.live_searcher is not None) else 0
        est_cost = (
            (usage_bucket["prompt_tokens"] / 1_000_000.0) * self.cost_per_1m_input_usd
            + (usage_bucket["completion_tokens"] / 1_000_000.0) * self.cost_per_1m_output_usd
        )
        telemetry = RunTelemetry(
            duration_seconds=duration_s,
            seconds_per_lead=round(duration_s / scored_count, 4) if scored_count > 0 else 0.0,
            searxng_queries=sx_queries,
            searxng_cache_hits=sx_hits,
            llm_calls=usage_bucket["calls"],
            llm_prompt_tokens=usage_bucket["prompt_tokens"],
            llm_completion_tokens=usage_bucket["completion_tokens"],
            llm_total_tokens=usage_bucket["total_tokens"],
            estimated_cost_usd=round(est_cost, 6),
            urls_checked=url_stats["checked"],
            urls_valid=url_stats["valid"],
            urls_repaired=url_stats["repaired"],
            urls_bot_blocked=url_stats["bot_blocked"],
            urls_dropped=url_stats["dropped"],
        )

        summary = {
            "received": len(normalized),
            "scored": scored_count,
            "skipped": len(skipped),
            "hot": sum(1 for l in scored_leads if l.band == "hot"),
            "warm": sum(1 for l in scored_leads if l.band == "warm"),
            "later": sum(1 for l in scored_leads if l.band == "later"),
        }
        meta = ScorerRunMeta(
            run_id=run_id or f"score-{uuid.uuid4().hex[:12]}",
            profile_company=profile.company_name,
            mode="llm" if effective_llm else "offline",
            output_language=rubric.output_language,
            weight_profile_version=self.weights.version,
            summary=summary,
            telemetry=telemetry,
            credits=credit_summary,
        )
        return ScorerResponse(run=meta, leads=scored_leads, skipped_leads=skipped)
