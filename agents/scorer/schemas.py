"""Pydantic v2 schemas for Agent 5 (Need Scorer) with Glass-Box XAI explanations."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from shared.schemas.lead_schemas import LeadTier, MatchedLead
from shared.schemas.output_schemas import CompanyProfile

Band = Literal["hot", "warm", "later"]
ConfidenceLevel = Literal["high", "medium", "low"]
OutputLanguage = Literal["en", "ar"]
ScaleTier = Literal["enterprise", "mid_market", "sme"]
LeadStatus = Literal["enriched", "partial", "not_found", "ambiguous", "raw"]
SignalType = Literal[
    "product_fit",
    "expansion",
    "new_product",
    "hiring",
    "tender",
    "trade_show",
    "regulation",
    "funding",
    "ads",
    "listed_company",
    "news",
    "size",
    "negative",
]
OutcomeType = Literal[
    "contacted",
    "replied",
    "meeting",
    "quote",
    "deal",
    "not_interested",
]


def _extract_filled_value(filled: dict[str, Any], key: str) -> Any:
    """Extract a scalar value from Agent 4's `filled` mapping (`{value, source_url, ...}` or bare)."""
    entry = filled.get(key)
    if isinstance(entry, dict):
        return entry.get("value")
    return entry


def _append_unique(items: list[str], value: str | None) -> None:
    if not value:
        return
    cleaned = str(value).strip()
    if cleaned and cleaned not in items:
        items.append(cleaned)


def _coerce_str_list(raw: Any) -> list[str]:
    """Normalize a list, tuple, set, or semicolon/comma-separated string into clean strings."""
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = re.split(r"[;,\n]+", raw)
        return [p.strip() for p in parts if p.strip()]
    if isinstance(raw, (list, tuple, set)):
        out: list[str] = []
        for item in raw:
            if isinstance(item, dict):
                val = item.get("name") or item.get("value")
                if val and str(val).strip():
                    out.append(str(val).strip())
            elif item is not None and str(item).strip():
                out.append(str(item).strip())
        return out
    return [str(raw).strip()] if str(raw).strip() else []


class EvidenceRecord(BaseModel):
    """A single immutable, URL-backed piece of evidence in a lead's verified pool."""

    model_config = ConfigDict(extra="ignore")

    evidence_id: str
    signal_type: SignalType
    claim: str
    source_url: str
    snippet: str = ""
    observed_date: str | None = None
    source_name: str = "lead"
    recency_weight: float = Field(default=1.0, ge=0.0, le=1.0)
    trust_weight: float = Field(default=1.0, ge=0.0, le=1.0)


class ScorerLeadInput(BaseModel):
    """Normalized lead representation accepting Agent 3, Agent 4, or identifier sample payloads."""

    model_config = ConfigDict(extra="ignore")

    company_id: str
    company_name: str
    country: str = ""
    city: str | None = None
    industry: str | None = None
    description: str | None = None
    products: list[str] = Field(default_factory=list)
    phone: str | None = None
    email: str | None = None
    website: str | None = None
    domain: str | None = None
    address: str | None = None
    company_size: str | None = None
    certifications: list[str] = Field(default_factory=list)
    export_countries: list[str] = Field(default_factory=list)
    founded: str | None = None
    linkedin_url: str | None = None
    source_urls: list[str] = Field(default_factory=list)
    buying_signals: list[str] = Field(default_factory=list)
    evidence: list[EvidenceRecord] = Field(default_factory=list)
    status: LeadStatus = "raw"
    identity_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    tier: LeadTier | None = None
    field_sources: dict[str, str] = Field(default_factory=dict)
    estimated_scale: Literal["micro_sme", "sme", "mid_enterprise"] | None = None
    promoted_from_silver: bool = False
    previous_score: int | None = None
    previous_band: Band | None = None

    @classmethod
    def from_matched_lead(cls, lead: MatchedLead) -> ScorerLeadInput:
        """Adapt a live Agent 3 `MatchedLead` into `ScorerLeadInput`."""
        category = None if not lead.category or lead.category == "Uncategorized" else lead.category
        city = lead.location if lead.location and lead.location != lead.country else None
        combined_signals: list[str] = []
        for sig in [*lead.buying_signals, *lead.buying_signals_matched]:
            _append_unique(combined_signals, sig)
        source_urls: list[str] = []
        for url in lead.source_urls:
            _append_unique(source_urls, url)
        return cls(
            company_id=str(lead.id),
            company_name=lead.company_name,
            country=lead.country,
            city=city,
            industry=category,
            description=lead.description,
            products=list(lead.subcategories),
            phone=lead.phone,
            email=lead.email,
            website=lead.website,
            domain=lead.domain,
            address=lead.address,
            company_size=lead.company_size,
            source_urls=source_urls,
            buying_signals=combined_signals,
            status="raw",
            identity_confidence=None,
            tier=lead.tier,
        )

    @classmethod
    def from_enriched_lead(cls, payload: dict[str, Any]) -> ScorerLeadInput:
        """Adapt Agent 4's planned enriched-lead JSON payload (`filled`, `extra`, `pages_read`)."""
        filled = payload.get("filled") or {}
        extra = payload.get("extra") or {}
        known = payload.get("known") or {}

        source_urls: list[str] = []
        field_sources: dict[str, str] = {}
        evidence_records: list[EvidenceRecord] = []

        for url in payload.get("source_urls") or []:
            _append_unique(source_urls, url)
        for url in payload.get("pages_read") or []:
            _append_unique(source_urls, url)

        def pick_field(name: str, fallback: Any = None) -> Any:
            entry = filled.get(name)
            if isinstance(entry, dict):
                val = entry.get("value")
                url = entry.get("source_url")
                if not url:
                    urls = entry.get("source_urls") or []
                    if urls:
                        url = urls[0]
                    for u in urls:
                        _append_unique(source_urls, u)
                if url:
                    _append_unique(source_urls, url)
                    field_sources[name] = str(url)
                    if val and name in ("description", "industry"):
                        conf_raw = entry.get("confidence")
                        trust = float(conf_raw) if conf_raw is not None else 0.85
                        evidence_records.append(
                            EvidenceRecord(
                                evidence_id=f"ev_a4_{name}_{len(evidence_records) + 1}",
                                signal_type="product_fit",
                                claim=str(val)[:300],
                                source_url=str(url),
                                snippet=str(entry.get("snippet") or val)[:300],
                                observed_date=entry.get("date"),
                                source_name="agent4_enrichment",
                                trust_weight=max(0.0, min(1.0, trust)),
                            )
                        )
                if val not in (None, ""):
                    return val
            elif entry not in (None, ""):
                return entry
            if known.get(name) not in (None, ""):
                return known[name]
            if payload.get(name) not in (None, ""):
                return payload[name]
            return fallback

        website = pick_field("website")
        domain = payload.get("domain") or known.get("domain")
        if not domain and website:
            cleaned = str(website).strip().lower()
            for prefix in ("https://", "http://", "www."):
                if cleaned.startswith(prefix):
                    cleaned = cleaned[len(prefix):]
            domain = cleaned.split("/", 1)[0].split("?", 1)[0].split(":", 1)[0] or None

        products = _coerce_str_list(
            extra.get("products")
            or _extract_filled_value(filled, "products")
            or payload.get("products")
        )
        certifications = _coerce_str_list(extra.get("certifications") or payload.get("certifications"))
        export_countries = _coerce_str_list(extra.get("export_countries") or payload.get("export_countries"))
        founded_raw = extra.get("founded") or payload.get("founded")
        founded = str(founded_raw) if founded_raw is not None else None
        linkedin_url = extra.get("linkedin_url") or payload.get("linkedin_url")
        if linkedin_url:
            _append_unique(source_urls, linkedin_url)

        raw_tier = payload.get("tier") or payload.get("level")
        tier: LeadTier | None = None
        if raw_tier == "gold":
            tier = "golden"
        elif raw_tier in ("golden", "silver", "bronze"):
            tier = raw_tier

        raw_status = str(payload.get("status") or "enriched").lower()
        status: LeadStatus = (
            raw_status
            if raw_status in ("enriched", "partial", "not_found", "ambiguous", "raw")
            else "enriched"
        )

        company_id = str(
            payload.get("company_key")
            or payload.get("company_id")
            or payload.get("id")
            or ""
        )
        company_name = str(
            payload.get("company_name") or _extract_filled_value(filled, "company_name") or ""
        )
        company_size = (
            extra.get("size_range")
            or extra.get("head_count")
            or pick_field("company_size")
            or payload.get("head_count")
        )

        return cls(
            company_id=company_id,
            company_name=company_name,
            country=str(payload.get("country") or ""),
            city=pick_field("city"),
            industry=pick_field("industry"),
            description=pick_field("description"),
            products=[str(p) for p in products if str(p).strip()],
            phone=pick_field("phone"),
            email=pick_field("email"),
            website=website,
            domain=domain,
            address=pick_field("address"),
            company_size=str(company_size) if company_size else None,
            certifications=[str(c) for c in certifications if str(c).strip()],
            export_countries=[str(c) for c in export_countries if str(c).strip()],
            founded=founded,
            linkedin_url=linkedin_url,
            source_urls=source_urls,
            buying_signals=[str(s) for s in (payload.get("buying_signals") or []) if str(s).strip()],
            evidence=evidence_records,
            status=status,
            identity_confidence=payload.get("identity_confidence"),
            tier=tier,
            field_sources=field_sources,
        )

    @classmethod
    def from_identifier_sample(cls, payload: dict[str, Any]) -> ScorerLeadInput:
        """Adapt an entry from `agents/identifier/samples/output_example.json`."""
        known = payload.get("known") or {}
        raw_tier = payload.get("level") or payload.get("tier")
        tier: LeadTier | None = None
        if raw_tier == "gold":
            tier = "golden"
        elif raw_tier in ("golden", "silver", "bronze"):
            tier = raw_tier

        source_urls: list[str] = []
        for url in payload.get("source_urls") or []:
            _append_unique(source_urls, url)

        website = known.get("website") or payload.get("website")
        domain = payload.get("domain")
        if not domain and website:
            cleaned = str(website).strip().lower()
            for prefix in ("https://", "http://", "www."):
                if cleaned.startswith(prefix):
                    cleaned = cleaned[len(prefix):]
            domain = cleaned.split("/", 1)[0].split("?", 1)[0].split(":", 1)[0] or None

        return cls(
            company_id=str(payload.get("company_key") or payload.get("company_id") or payload.get("id") or ""),
            company_name=str(payload.get("company_name") or ""),
            country=str(payload.get("country") or ""),
            city=payload.get("city"),
            industry=payload.get("industry"),
            description=known.get("description") or payload.get("description"),
            products=[str(p) for p in (payload.get("products") or []) if str(p).strip()],
            phone=known.get("phone") or payload.get("phone"),
            email=known.get("email") or payload.get("email"),
            website=website,
            domain=domain,
            address=known.get("address") or payload.get("address"),
            company_size=known.get("company_size") or payload.get("company_size"),
            source_urls=source_urls,
            status="raw",
            identity_confidence=None,
            tier=tier,
        )


class NeedRubric(BaseModel):
    """Translates a client's `CompanyProfile` into transparent scoring criteria."""

    client_company: str
    output_language: OutputLanguage = "en"
    ideal_buyer_summary: str
    positive_product_indicators: list[str] = Field(default_factory=list)
    target_segments: list[str] = Field(default_factory=list)
    target_countries: list[str] = Field(default_factory=list)
    home_country: str | None = None
    offering_pitch_map: dict[str, str] = Field(default_factory=dict)
    scale_tier: ScaleTier = "mid_market"
    competitor_indicators: list[str] = Field(default_factory=list)
    in_house_indicators: list[str] = Field(default_factory=list)
    non_b2b_indicators: list[str] = Field(default_factory=list)
    reseller_indicators: list[str] = Field(default_factory=list)


class ScoreBreakdown(BaseModel):
    """Human-readable additive decomposition of `need_score`."""

    product_fit: float
    timing: float
    size: float
    reachability: float
    confidence: float
    negative: float


class ScoreReason(BaseModel):
    """A customer-facing reason backed by a verified `source_url`."""

    text: str
    source_url: str
    date: str | None = None
    category: SignalType = "product_fit"
    evidence_id: str | None = None


class ContactInfo(BaseModel):
    """Company-only contact channels (personal/freemail addresses stripped)."""

    phone: str | None = None
    email: str | None = None
    website: str | None = None


class FeatureContribution(BaseModel):
    """Exact additive / Shapley-baseline attribution for one scoring feature."""

    feature: str
    dimension: Literal["product_fit", "timing", "size", "reachability", "confidence", "negative"]
    raw_value: float
    weight: float
    points: float
    baseline_points: float
    shap_delta: float
    recency_weight: float | None = None
    evidence_ids: list[str] = Field(default_factory=list)
    rationale: str


class CounterfactualHint(BaseModel):
    """Minimal actionable evidence/field upgrades to lift a lead into a higher band."""

    target_band: Band
    points_needed: float
    actionable_changes: list[str] = Field(default_factory=list)


class SignalLiftItem(BaseModel):
    """Exact contribution of one verified buying signal to the lead's score."""

    signal_type: str
    observed_date: str | None = None
    recency_weight: float
    points: float
    quote: str
    source_url: str


class PromotionXAI(BaseModel):
    """Explainability metadata for Silver+, Silver->Gold promoted, and signal-promoted leads."""

    xai_track: Literal["gold", "silver_plus", "promoted_gold", "signal_promoted"]
    lead_tier: Literal["gold", "silver_plus"]
    estimated_scale: Literal["micro_sme", "sme", "mid_enterprise"] | None = None
    score_cap: int = 100
    cap_applied: bool = False
    promoted_from_silver: bool = False
    previous_tier: Literal["silver_plus"] | None = None
    previous_score: int | None = None
    previous_band: Band | None = None
    score_delta: int | None = None
    promotion_summary: str = ""
    signal_boost_points: float = 0.0
    score_without_signals: int | None = None
    band_without_signals: Band | None = None
    band_lifted_by_signals: bool = False
    verified_signals: list[SignalLiftItem] = Field(default_factory=list)


class XAIExplanation(BaseModel):
    """Intrinsic Glass-Box Explainable AI audit object for one scored lead."""

    base_score: float
    raw_score: float
    final_score: int = Field(ge=0, le=100)
    confidence_score: float = Field(ge=0.0, le=1.0)
    feature_contributions: list[FeatureContribution] = Field(default_factory=list)
    top_positive_drivers: list[str] = Field(default_factory=list)
    top_negative_drivers: list[str] = Field(default_factory=list)
    contrastive_note: str = ""
    counterfactuals: list[CounterfactualHint] = Field(default_factory=list)
    missing_evidence: list[str] = Field(default_factory=list)
    dropped_unverified_claims: int = 0
    weight_profile_version: str = "v1.0-default"
    promotion: PromotionXAI | None = None


class ScoredLead(BaseModel):
    """Spec-compliant customer output for one ranked lead plus its Glass-Box XAI audit."""

    rank: int
    company_id: str
    company_name: str
    need_score: int = Field(ge=0, le=100)
    band: Band
    score_confidence: ConfidenceLevel
    breakdown: ScoreBreakdown
    why_now: str
    reasons: list[ScoreReason] = Field(default_factory=list)
    pitch_angle: str
    contact: ContactInfo
    risks: list[str] = Field(default_factory=list)
    xai: XAIExplanation


class SkippedLead(BaseModel):
    """Lead held back from scoring by the eligibility gate."""

    company_id: str
    company_name: str
    status: LeadStatus
    reason: str


class RunTelemetry(BaseModel):
    """Execution time, search calls, LLM token usage, and estimated cost for a scoring run."""

    duration_seconds: float = 0.0
    seconds_per_lead: float = 0.0
    searxng_queries: int = 0
    searxng_cache_hits: int = 0
    llm_calls: int = 0
    llm_prompt_tokens: int = 0
    llm_completion_tokens: int = 0
    llm_total_tokens: int = 0
    estimated_cost_usd: float = 0.0
    urls_checked: int = 0
    urls_valid: int = 0
    urls_repaired: int = 0
    urls_bot_blocked: int = 0
    urls_dropped: int = 0


class GoldenCreditPolicy(BaseModel):
    """Policy governing Agent 3 -> Agent 5 golden-lead fast-track and credit budget."""

    golden_only: bool = False
    max_credits: int | None = Field(default=None, ge=0)
    credit_cost_per_lead: int = Field(default=1, ge=1)
    allow_enriched: bool = True


class CreditSummary(BaseModel):
    """Accounting summary for golden-lead credits consumed during a scoring run."""

    golden_only: bool = False
    allocated: int | None = None
    used: int = 0
    remaining: int | None = None
    cost_per_lead: int = 1
    golden_leads_scored: int = 0


class ScorerRunMeta(BaseModel):
    """Metadata describing a single scoring run."""

    run_id: str
    profile_company: str
    generated_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    mode: Literal["llm", "offline"] = "offline"
    output_language: OutputLanguage = "en"
    weight_profile_version: str = "v1.0-default"
    summary: dict[str, int] = Field(default_factory=dict)
    telemetry: RunTelemetry = Field(default_factory=RunTelemetry)
    credits: CreditSummary = Field(default_factory=CreditSummary)


class ScorerResponse(BaseModel):
    """Top-level response returned by `NeedScorerAgent.score(...)`."""

    run: ScorerRunMeta
    leads: list[ScoredLead] = Field(default_factory=list)
    skipped_leads: list[SkippedLead] = Field(default_factory=list)


class LeadOutcome(BaseModel):
    """Client feedback event used for interpretable weight calibration (Phase 4)."""

    company_id: str
    sector: str = "general"
    outcome: OutcomeType
    reason: str | None = None
    recorded_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    feature_vector: dict[str, float] = Field(default_factory=dict)


class CalibrationReport(BaseModel):
    """Auditable before/after summary produced by `WeightCalibrator.fit(...)`."""

    previous_version: str
    new_version: str
    sector: str
    samples_used: int
    positive_samples: int
    negative_samples: int
    weights_before: dict[str, float] = Field(default_factory=dict)
    weights_after: dict[str, float] = Field(default_factory=dict)
    weight_deltas: dict[str, float] = Field(default_factory=dict)
    feature_importance: list[tuple[str, float]] = Field(default_factory=list)
    precision_at_10_before: float = 0.0
    precision_at_10_after: float = 0.0
    ndcg_at_10_before: float = 0.0
    ndcg_at_10_after: float = 0.0
