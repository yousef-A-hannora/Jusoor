import asyncio
from dataclasses import dataclass
import json
import logging
import math
import os
import re
from typing import Any
from uuid import uuid4

from dotenv import load_dotenv
from openai import OpenAIError

from shared.tracing import AsyncOpenAI, trace_metadata
from shared.prompts import get_prompt

from agents.identifier.clients import EnricherClient, ScorerClient
from agents.identifier.prompts import (
    BATCH_SCORING_PROMPT,
    CATEGORY_EXPANSION_PROMPT,
)
from shared.db.duckdb_repository import COUNTRY_NAME_TO_CODE, normalize_country_codes
from shared.schemas.lead_schemas import (
    DecisionMaker,
    EnricherCompletion,
    LeadMatchResponse,
    LeadRecord,
    LeadTier,
    MatchedLead,
)
from shared.schemas.output_schemas import CompanyProfile

load_dotenv()
logger = logging.getLogger("jusoor.leads")

# Coarse regional groupings to reward nearby countries when exact country differs.
REGION_GROUPS: dict[str, set[str]] = {
    "mena": {
        "egypt", "eg", "saudi arabia", "sa", "ksa", "uae", "ae", "united arab emirates",
        "jordan", "jo", "morocco", "tunisia", "algeria", "kuwait", "kw", "qatar", "qa",
        "bahrain", "bh", "oman", "om", "lebanon", "iraq", "libya", "mena",
    },
    "europe": {
        "germany", "france", "italy", "spain", "uk", "united kingdom",
        "netherlands", "poland", "turkey", "greece",
    },
    "north_america": {"usa", "united states", "canada", "mexico"},
    "asia": {"china", "india", "japan", "south korea", "indonesia", "vietnam"},
}

STOPWORDS = {
    "and", "the", "for", "with", "from", "that", "this", "into", "their",
    "solutions", "services", "products", "company", "companies", "business",
    "businesses", "industry", "industrial", "sector", "sectors", "manufacturers",
    "manufacturer", "requiring", "including", "custom", "customized", "high",
    "quality", "other", "general", "global", "international", "serving",
}


MIN_FIT = 0.3          # measured on 4 clients (2026-12-21): below it, companies only share a general word like "factory"


def _tokenize(text: str) -> set[str]:
    tokens = re.findall(r"[\w\u0600-\u06FF]+", text.lower())
    return {t for t in tokens if len(t) >= 3 and t not in STOPWORDS}


def _country_region(country: str | None) -> str | None:
    if not country:
        return None
    norm = country.strip().lower()
    for region, members in REGION_GROUPS.items():
        if norm in members:
            return region
    return None


def _compute_tier_quotas(total: int, tiers: tuple[LeadTier, ...]) -> dict[LeadTier, int]:
    if len(tiers) == 1:
        return {tiers[0]: total}
    golden = round(total * 0.50)
    bronze = round(total * 0.25)
    silver = total - golden - bronze
    return {"golden": golden, "bronze": bronze, "silver": silver}


def _detect_fields_for_agent3(lead: LeadRecord) -> list[str]:
    """Uniformly list missing enrichable fields across all tiers (no bronze-only company_size)."""
    missing = [f for f in lead.missing_fields if f != "company_size"]
    field_values = {
        "phone": lead.phone,
        "email": lead.email,
        "website": lead.website,
        "industry": None if not lead.category or lead.category == "Uncategorized" else lead.category,
        "description": lead.description,
        "address": lead.address,
    }
    for field_name, value in field_values.items():
        if not value and field_name not in missing:
            missing.append(field_name)
    return missing


@dataclass
class _ScoredLead:
    matched: MatchedLead
    fit_score: float
    location_score: float
    overall_score: float


class LeadMatcherAgent:
    """Matches a CompanyProfile to the companies that could buy.

    Only gold companies by default: they are complete, so every lead goes straight to the need scorer. The enricher
    works 24/7 on the other levels to turn them into gold. `tiers=ALL_TIERS` brings back the 50/25/25 quota."""

    ALL_TIERS: tuple[LeadTier, ...] = ("golden", "bronze", "silver")

    def __init__(
        self,
        repository: Any,
        model: str | None = None,
        api_key: str | None = None,
        batch_size: int = 10,
        tiers: tuple[LeadTier, ...] = ("golden",),
        by_meaning: bool = True,
        gold_lead_threshold: int | None = None,
        enricher_timeout: float | None = None,
        scorer_client: ScorerClient | None = None,
        enricher_client: EnricherClient | None = None,
    ):
        self.by_meaning = by_meaning
        self.tiers = tiers
        self.repository = repository
        self.model = model or os.getenv("LEADS_MODEL") or os.getenv("PROFILE_MODEL", "openrouter/free")
        self.api_key = api_key if api_key is not None else os.getenv("OPENROUTER_API_KEY", "")
        self.base_url = os.getenv("OPENROUTER_BASE_URL") or "https://openrouter.ai/api/v1"
        self.batch_size = batch_size
        self.gold_lead_threshold = (
            gold_lead_threshold
            if gold_lead_threshold is not None
            else int(os.getenv("GOLD_LEAD_THRESHOLD", "100"))
        )
        self.enricher_timeout = (
            enricher_timeout
            if enricher_timeout is not None
            else float(os.getenv("ENRICHER_TIMEOUT", "60"))
        )
        self.scorer_client = scorer_client or ScorerClient()
        self.enricher_client = enricher_client or EnricherClient()
        self._client: AsyncOpenAI | None = None

    def _get_client(self) -> AsyncOpenAI | None:
        if not self.api_key:
            return None
        if self._client is None:
            self._client = AsyncOpenAI(
                api_key=self.api_key,
                base_url=self.base_url,
                timeout=30.0,
            )
        return self._client

    def _extra(self) -> dict[str, Any]:
        """Only OpenRouter knows this option; other APIs refuse it."""
        return {"extra_body": {"reasoning": {"enabled": False}}} if "openrouter" in self.base_url else {}

    async def make_plan(self, profile: CompanyProfile, use_llm: bool = True) -> dict[str, Any]:
        """What to search for, as plain lists: saved with the ticket, so a company that becomes gold later is
        compared with the same plan (fit)."""
        categories, keywords, priority, countries, ideal_buyer = await self._expand_profile(profile, use_llm=use_llm)
        return {
            "categories": categories,
            "keywords": sorted(keywords),
            "priority_keywords": priority,
            "countries": sorted(countries),
            "ideal_buyer": ideal_buyer,            # the LLM's description of the buyers, for the search by meaning
        }

    def fit(self, lead: LeadRecord, profile: CompanyProfile, plan: dict[str, Any]) -> tuple[float, str]:
        """(fit score 0 to 1, explanation) of one company for a saved plan."""
        scored = self._deterministic_score(
            lead=lead,
            profile=profile,
            target_categories=plan["categories"],
            keywords=set(plan["keywords"]),
            target_countries=set(plan["countries"]),
        )
        return scored.fit_score, scored.matched.explanation

    async def _attach_decision_makers(self, leads: list[MatchedLead]) -> None:
        if not leads or not hasattr(self.repository, "decision_makers"):
            return
        people = await asyncio.to_thread(
            self.repository.decision_makers, [lead.id for lead in leads]
        )
        for lead in leads:
            lead.decision_makers = [
                DecisionMaker(**person) for person in people.get(lead.id, [])
            ]

    async def match(
        self,
        profile: CompanyProfile,
        total_leads: int = 1000,
        use_llm: bool = True,
        plan: dict[str, Any] | None = None,
    ) -> LeadMatchResponse:
        """Execute the 8-step Gold-first + Silver SQL fallback + Enricher + Scorer ticket flow."""
        plan = plan or await self.make_plan(profile, use_llm=use_llm)
        target_categories, priority_keywords = plan["categories"], plan["priority_keywords"]
        keywords, target_countries = set(plan["keywords"]), set(plan["countries"])
        # Never more than the client asked for.
        threshold = min(self.gold_lead_threshold, total_leads)
        quotas = _compute_tier_quotas(total_leads, self.tiers)
        self_name_norm = profile.company_name.strip().lower()
        ticket_id = uuid4().hex

        # Step 1: Query Gold first (RAG + SQL).
        shortlists_by_tier: dict[LeadTier, list[_ScoredLead]] = {}
        for tier in self.tiers:
            shortlist_limit = max(quotas[tier] + 10, int(quotas[tier] * 1.5))
            similarity: dict[str, float] = {}
            close: list[LeadRecord] = []
            if tier == "golden" and self.by_meaning and hasattr(self.repository, "search_by_meaning"):
                try:
                    found = await asyncio.to_thread(self.repository.search_by_meaning, plan, shortlist_limit)
                    close = [lead for lead, _ in found]
                    similarity = {lead.id: value for lead, value in found}
                except (OpenAIError, RuntimeError) as exc:
                    logger.warning("the embedding API does not answer (%s): matching by words", exc)
            if hasattr(self.repository, "search_candidates"):
                candidates = await asyncio.to_thread(
                    self.repository.search_candidates,
                    tier=tier,
                    keywords=keywords | _tokenize(" ".join(target_categories)),
                    countries=target_countries,
                    home_country=profile.country or "",
                    exclude_company_name=profile.company_name,
                    limit=max(shortlist_limit * 2, 60),
                    priority_keywords=priority_keywords,
                    business_model=profile.business_model,
                )
            else:
                candidates = await asyncio.to_thread(self.repository.get_by_tier, tier)

            candidates = [
                lead
                for lead in [*close, *(lead for lead in candidates if lead.id not in similarity)]
                if lead.company_name.strip().lower() != self_name_norm
            ]

            pre_scored = [
                self._deterministic_score(
                    lead=lead,
                    profile=profile,
                    target_categories=target_categories,
                    keywords=keywords,
                    target_countries=target_countries,
                    similarity=similarity.get(lead.id, 0.0),
                )
                for lead in candidates
            ]
            pre_scored.sort(key=lambda item: item.overall_score, reverse=True)
            shortlists_by_tier[tier] = pre_scored[:shortlist_limit]

        scored_by_tier: dict[LeadTier, list[_ScoredLead]] = {}
        if use_llm and self._get_client() is not None:
            shared_semaphore = asyncio.Semaphore(4)
            refined_lists = await asyncio.gather(
                *(
                    self._llm_refine_matches(
                        profile, shortlists_by_tier[t], semaphore=shared_semaphore
                    )
                    for t in self.tiers
                )
            )
            for tier, refined in zip(self.tiers, refined_lists):
                refined.sort(key=lambda item: item.overall_score, reverse=True)
                scored_by_tier[tier] = refined
        else:
            scored_by_tier = shortlists_by_tier

        selected, tier_breakdown = self._select_with_quotas(
            scored_by_tier=scored_by_tier,
            quotas=quotas,
            total_leads=total_leads,
        )
        gold_leads = [item.matched for item in selected]
        await self._attach_decision_makers(gold_leads)
        gold_count = len(gold_leads)

        # Step 2: Normal path when Gold meets or exceeds GOLD_LEAD_THRESHOLD.
        if gold_count >= threshold:
            await self.scorer_client.send(
                ticket_id=ticket_id,
                ticket_status="final",
                profile=profile,
                leads=gold_leads,
            )
            return LeadMatchResponse(
                company_name=profile.company_name,
                ticket_id=ticket_id,
                ticket_status="final",
                shortfall=0,
                total_requested=total_leads,
                total_returned=gold_count,
                tier_breakdown=tier_breakdown,
                leads=gold_leads,
            )

        # Step 3: Query Silver via direct SQL (no embeddings or RAG), excluding Gold matches.
        needed = threshold - gold_count
        gold_ids = {lead.id for lead in gold_leads}
        gold_names = {lead.company_name.strip().lower() for lead in gold_leads}

        if hasattr(self.repository, "search_silver_sql"):
            silver_candidates = await asyncio.to_thread(
                self.repository.search_silver_sql,
                keywords=keywords | _tokenize(" ".join(target_categories)),
                countries=target_countries,
                home_country=profile.country or "",
                exclude_company_name=profile.company_name,
                exclude_ids=gold_ids,
                exclude_names=gold_names,
                limit=needed,
                priority_keywords=priority_keywords,
                business_model=profile.business_model,
            )
        else:
            raw_silver = await asyncio.to_thread(self.repository.get_by_tier, "silver")
            silver_candidates = [
                lead
                for lead in raw_silver
                if lead.id not in gold_ids
                and lead.company_name.strip().lower() not in gold_names
                and lead.company_name.strip().lower() != self_name_norm
            ][:needed]

        # Step 4: Send Gold companies to Scorer immediately.
        if not silver_candidates:
            await self.scorer_client.send(
                ticket_id=ticket_id,
                ticket_status="final",
                profile=profile,
                leads=gold_leads,
            )
            shortfall = threshold - gold_count
            logger.warning(
                "Shortfall [ticket=%s]: gold=%d < threshold=%d and no matching Silver companies found (shortfall=%d).",
                ticket_id,
                gold_count,
                threshold,
                shortfall,
            )
            return LeadMatchResponse(
                company_name=profile.company_name,
                ticket_id=ticket_id,
                ticket_status="final",
                shortfall=shortfall,
                total_requested=total_leads,
                total_returned=gold_count,
                tier_breakdown=tier_breakdown,
                leads=gold_leads,
            )

        await self.scorer_client.send(
            ticket_id=ticket_id,
            ticket_status="pending",
            profile=profile,
            leads=gold_leads,
        )

        # Step 5 & 6: Send Silver to Enricher with same ticket_id, wait for completion, fetch promoted Gold by ID.
        completion: EnricherCompletion = await self.enricher_client.enrich_and_wait(
            ticket_id=ticket_id,
            profile=profile,
            silver_leads=silver_candidates,
            timeout=self.enricher_timeout,
        )

        promoted_records: list[LeadRecord] = []
        if completion.promoted_ids:
            if hasattr(self.repository, "fetch_gold_by_ids"):
                promoted_records = await asyncio.to_thread(
                    self.repository.fetch_gold_by_ids, completion.promoted_ids
                )
            else:
                all_gold = await asyncio.to_thread(self.repository.get_by_tier, "golden")
                wanted_ids = set(completion.promoted_ids)
                promoted_records = [lead for lead in all_gold if lead.id in wanted_ids]

        # Exclude any company already sent in Step 4 and the supplier itself.
        newly_promoted_records: list[LeadRecord] = []
        seen_new_ids = set(gold_ids)
        seen_new_names = set(gold_names)
        for rec in promoted_records:
            norm_name = rec.company_name.strip().lower()
            if rec.id in seen_new_ids or norm_name in seen_new_names or norm_name == self_name_norm:
                continue
            seen_new_ids.add(rec.id)
            seen_new_names.add(norm_name)
            newly_promoted_records.append(rec)

        newly_promoted_scored = [
            self._deterministic_score(
                lead=rec,
                profile=profile,
                target_categories=target_categories,
                keywords=keywords,
                target_countries=target_countries,
            )
            for rec in newly_promoted_records
        ]
        if use_llm and self._get_client() is not None and newly_promoted_scored:
            newly_promoted_scored = await self._llm_refine_matches(
                profile, newly_promoted_scored, semaphore=asyncio.Semaphore(4)
            )
        newly_promoted_leads = [item.matched for item in newly_promoted_scored]
        await self._attach_decision_makers(newly_promoted_leads)

        # Step 7 & 8: Send ONLY newly promoted companies to Scorer, mark "final", log any shortfall.
        await self.scorer_client.send(
            ticket_id=ticket_id,
            ticket_status="final",
            profile=profile,
            leads=newly_promoted_leads,
        )

        combined_leads = [*gold_leads, *newly_promoted_leads]
        total_final = len(combined_leads)
        shortfall = max(0, threshold - total_final)
        if shortfall > 0 or completion.timed_out or completion.failed_ids:
            logger.warning(
                "Shortfall/enrichment summary [ticket=%s]: gold=%d silver_sent=%d promoted=%d failed=%d timed_out=%s total=%d/%d shortfall=%d.",
                ticket_id,
                gold_count,
                len(silver_candidates),
                len(newly_promoted_leads),
                len(completion.failed_ids),
                completion.timed_out,
                total_final,
                threshold,
                shortfall,
            )

        return LeadMatchResponse(
            company_name=profile.company_name,
            ticket_id=ticket_id,
            ticket_status="final",
            shortfall=shortfall,
            total_requested=total_leads,
            total_returned=total_final,
            tier_breakdown={"golden": total_final},
            leads=combined_leads,
        )

    async def _expand_profile(
        self, profile: CompanyProfile, use_llm: bool
    ) -> tuple[list[str], set[str], list[str], set[str], str]:
        base_categories: list[str] = []
        for item in [
            *profile.target_buyer_segments,
            *profile.stated_customers,
            *profile.secondary_domains,
        ]:
            if item and item not in base_categories:
                base_categories.append(item)

        if not base_categories and profile.primary_domain:
            base_categories.append(profile.primary_domain)

        target_countries = {
            c.strip().lower()
            for c in ([profile.country] if profile.country else []) + profile.geography_served
            if c and len(c.strip()) <= 40 and "not named" not in c.lower()
        }

        keywords: set[str] = set()
        for text in [
            profile.primary_domain,
            *profile.secondary_domains,
            *profile.target_buyer_segments,
            *profile.stated_customers,
            *[o.name for o in profile.offerings],
            *[o.category for o in profile.offerings],
            *[o.description for o in profile.offerings],
        ]:
            keywords |= _tokenize(text)

        llm_priority_keywords: list[str] = []
        ideal_buyer = ""
        client = self._get_client() if use_llm else None
        if client is not None:
            for attempt in range(2):
                try:
                    system_prompt = get_prompt(
                        "jusoor/identifier/expand-company-categories", CATEGORY_EXPANSION_PROMPT,
                    )
                    resp = await client.chat.completions.create(
                        name="expand-company-categories",
                        metadata=trace_metadata(),
                        **system_prompt.trace_kwargs,
                        model=self.model,
                        messages=[
                            {"role": "system", "content": system_prompt.text},
                            {"role": "user", "content": profile.model_dump_json()},
                        ],
                        temperature=0.2,
                        max_tokens=1200,
                        **self._extra(),
                    )
                    content = resp.choices[0].message.content or ""
                    parsed = self._parse_json(content)
                    if not isinstance(parsed, dict):
                        if attempt == 0:
                            await asyncio.sleep(1.0)
                            continue
                        logger.warning(
                            "LLM profile expansion returned empty/unparseable JSON, using deterministic fallback."
                        )
                        break

                    for cat in parsed.get("target_categories", []):
                        if isinstance(cat, str) and cat not in base_categories:
                            base_categories.append(cat)
                            for tok in sorted(_tokenize(cat)):
                                if tok not in llm_priority_keywords:
                                    llm_priority_keywords.append(tok)
                    for kw in parsed.get("buying_keywords", []):
                        if isinstance(kw, str):
                            toks = _tokenize(kw)
                            keywords |= toks
                            for tok in sorted(toks):
                                if tok not in llm_priority_keywords:
                                    llm_priority_keywords.append(tok)
                    for ctry in parsed.get("target_countries", []):
                        if isinstance(ctry, str) and ctry.strip():
                            target_countries.add(ctry.strip().lower())
                    if isinstance(parsed.get("rag_query"), str):
                        ideal_buyer = parsed["rag_query"].strip()
                    break
                except Exception as exc:
                    if attempt == 0:
                        await asyncio.sleep(1.0)
                        continue
                    logger.warning("LLM profile expansion failed, using deterministic fallback: %s", exc)

        # Deterministic ordered priority list: LLM buyer/Arabic keywords first, then stated segments/domains.
        priority_keywords: list[str] = list(llm_priority_keywords)
        for text in [
            *profile.target_buyer_segments,
            *profile.stated_customers,
            *profile.secondary_domains,
            profile.primary_domain,
        ]:
            for tok in sorted(_tokenize(text)):
                if tok not in priority_keywords:
                    priority_keywords.append(tok)

        return base_categories, keywords, priority_keywords, target_countries, ideal_buyer

    def _deterministic_score(
        self,
        lead: LeadRecord,
        profile: CompanyProfile,
        target_categories: list[str],
        keywords: set[str],
        target_countries: set[str],
        similarity: float = 0.0,
    ) -> _ScoredLead:
        lead_text = " ".join(
            [
                lead.company_name,
                lead.category,
                " ".join(lead.subcategories),
                lead.description or "",
                " ".join(lead.buying_signals),
            ]
        )
        lead_tokens = _tokenize(lead_text)
        cat_tokens = _tokenize(lead.category + " " + " ".join(lead.subcategories))
        name_tokens = _tokenize(lead.company_name)

        # Category, company-name, and keyword fit
        target_cat_tokens = _tokenize(" ".join(target_categories))
        all_target_tokens = keywords | target_cat_tokens
        cat_overlap = len(cat_tokens & target_cat_tokens)
        name_overlap = len(name_tokens & all_target_tokens)
        kw_overlap = len(lead_tokens & keywords)

        matched_signals = [
            sig for sig in lead.buying_signals if _tokenize(sig) & all_target_tokens
        ]

        # Score fit between 0.0 and 1.0 (internal only; not exposed in output schema)
        raw_fit = (
            min(cat_overlap, 3) * 0.22
            + min(name_overlap, 2) * 0.14
            + min(kw_overlap, 5) * 0.06
            + min(len(matched_signals), 2) * 0.08
        )
        if cat_tokens and cat_tokens <= target_cat_tokens:
            raw_fit = max(raw_fit, MIN_FIT)      # exactly a buyer industry ("Hospitals"), even with a short record
        fit_score = round(min(1.0, max(raw_fit, similarity)), 3)

        # Location & country score (handles both full names like 'Egypt' and ISO codes like 'EG')
        lead_country_raw = lead.country.strip().lower()
        lead_code = COUNTRY_NAME_TO_CODE.get(lead_country_raw, lead_country_raw).lower()
        profile_country_raw = (profile.country or "").strip().lower()
        profile_code = COUNTRY_NAME_TO_CODE.get(profile_country_raw, profile_country_raw).lower()
        target_codes = {c.lower() for c in normalize_country_codes(target_countries)}
        lead_region = _country_region(lead.country)
        target_regions = {
            r for r in (_country_region(c) for c in target_countries) if r is not None
        }

        if profile_code and (lead_country_raw == profile_country_raw or lead_code == profile_code):
            location_score = 1.0
            geo_reason = f"Located in {lead.location}, {lead.country} (exact home-country match)."
        elif lead_country_raw in target_countries or lead_code in target_codes:
            location_score = 0.9
            geo_reason = f"Located in {lead.location}, {lead.country} (listed in target geography)."
        elif lead_region and lead_region in target_regions:
            location_score = 0.7
            geo_reason = f"Located in {lead.location}, {lead.country} (nearby regional market)."
        else:
            location_score = 0.3
            geo_reason = f"Located in {lead.location}, {lead.country} (outside primary target geography)."

        overall_score = round(0.68 * fit_score + 0.32 * location_score, 3)
        fields_for_agent3 = _detect_fields_for_agent3(lead)

        tier_note = (
            f"{lead.tier.capitalize()} record (all core profile and contact fields present)."
            if not fields_for_agent3
            else f"{lead.tier.capitalize()} record (missing fields: {', '.join(fields_for_agent3)})."
        )
        signal_note = (
            f" Matched buying signals: {', '.join(matched_signals)}."
            if matched_signals
            else ""
        )
        explanation = (
            f"{lead.company_name} ({lead.category}) aligns with {profile.company_name}'s "
            f"{profile.primary_domain} offerings. "
            f"{geo_reason}{signal_note} {tier_note}"
        )

        matched = MatchedLead(
            id=lead.id,
            company_name=lead.company_name,
            tier=lead.tier,
            category=lead.category,
            subcategories=lead.subcategories,
            country=lead.country,
            location=lead.location,
            description=lead.description,
            email=lead.email,
            phone=lead.phone,
            website=lead.website,
            domain=lead.domain,
            address=lead.address,
            company_size=lead.company_size,
            buying_signals=lead.buying_signals,
            source_urls=lead.source_urls,
            buying_signals_matched=matched_signals,
            explanation=explanation,
            fit_score=fit_score,
            fields_for_agent3=fields_for_agent3,
        )
        return _ScoredLead(
            matched=matched,
            fit_score=fit_score,
            location_score=location_score,
            overall_score=overall_score,
        )

    async def _llm_refine_matches(
        self,
        profile: CompanyProfile,
        candidates: list[_ScoredLead],
        semaphore: asyncio.Semaphore | None = None,
    ) -> list[_ScoredLead]:
        client = self._get_client()
        if client is None:
            return candidates

        refined_map: dict[str, dict[str, Any]] = {}
        profile_summary = {
            "company_name": profile.company_name,
            "country": profile.country,
            "primary_domain": profile.primary_domain,
            "secondary_domains": profile.secondary_domains,
            "business_model": profile.business_model,
            "offerings": [o.name for o in profile.offerings[:8]],
            "target_buyer_segments": profile.target_buyer_segments,
            "geography_served": profile.geography_served,
        }

        batches = [
            candidates[i : i + self.batch_size]
            for i in range(0, len(candidates), self.batch_size)
        ]
        if semaphore is None:
            semaphore = asyncio.Semaphore(4)

        async def _score_batch(batch: list[_ScoredLead]) -> list[dict[str, Any]]:
            batch_payload = [
                {
                    "id": item.matched.id,
                    "company_name": item.matched.company_name,
                    "category": item.matched.category,
                    "country": item.matched.country,
                    "location": item.matched.location,
                    "description": (item.matched.description or "")[:300] or None,
                    "buying_signals": item.matched.buying_signals[:2],
                }
                for item in batch
            ]
            async with semaphore:
                for attempt in range(2):
                    try:
                        system_prompt = get_prompt(
                            "jusoor/identifier/score-company-match-batch", BATCH_SCORING_PROMPT,
                        )
                        resp = await client.chat.completions.create(
                            name="score-company-match-batch",
                            metadata=trace_metadata(),
                            **system_prompt.trace_kwargs,
                            model=self.model,
                            messages=[
                                {"role": "system", "content": system_prompt.text},
                                {
                                    "role": "user",
                                    "content": json.dumps(
                                        {"company_profile": profile_summary, "candidates": batch_payload}
                                    ),
                                },
                            ],
                            temperature=0.2,
                            max_tokens=1600,
                            response_format={"type": "json_object"},
                            **self._extra(),
                        )
                        parsed = self._parse_json(resp.choices[0].message.content or "")
                        if isinstance(parsed, dict) and isinstance(parsed.get("results"), list):
                            return [
                                row
                                for row in parsed.get("results", [])
                                if isinstance(row, dict) and "id" in row
                            ]
                        if attempt == 0:
                            await asyncio.sleep(1.0)
                            continue
                        logger.warning(
                            "LLM batch scoring returned empty/unparseable JSON, keeping deterministic scores."
                        )
                    except Exception as exc:
                        if attempt == 0:
                            await asyncio.sleep(1.5)
                            continue
                        logger.warning("LLM batch scoring failed, keeping deterministic scores: %s", exc)
            return []

        batch_results = await asyncio.gather(*(_score_batch(b) for b in batches))
        for rows in batch_results:
            for row in rows:
                refined_map[str(row["id"])] = row

        updated: list[_ScoredLead] = []
        for item in candidates:
            llm_row = refined_map.get(item.matched.id)
            if not llm_row:
                updated.append(item)
                continue

            competitor = llm_row.get("is_competitor") is True
            fit_score = 0.0 if competitor else self._clamp_score(llm_row.get("fit_score"), item.fit_score)
            loc_score = self._clamp_score(llm_row.get("location_score"), item.location_score)
            overall = round(0.68 * fit_score + 0.32 * loc_score, 3)
            explanation = str(llm_row.get("explanation") or item.matched.explanation).strip()
            signals = llm_row.get("buying_signals_matched")
            if not isinstance(signals, list):
                signals = item.matched.buying_signals_matched

            updated_matched = item.matched.model_copy(
                update={
                    "buying_signals_matched": [str(s) for s in signals],
                    "explanation": explanation,
                    "fit_score": fit_score,
                }
            )
            updated.append(
                _ScoredLead(
                    matched=updated_matched,
                    fit_score=fit_score,
                    location_score=loc_score,
                    overall_score=overall,
                )
            )
        return updated

    def _select_with_quotas(
        self,
        scored_by_tier: dict[LeadTier, list[_ScoredLead]],
        quotas: dict[LeadTier, int],
        total_leads: int,
    ) -> tuple[list[_ScoredLead], dict[str, int]]:
        selected: list[_ScoredLead] = []
        selected_ids: set[str] = set()
        selected_names: set[str] = set()
        breakdown = {"golden": 0, "bronze": 0, "silver": 0}
        # Below MIN_FIT a company only shares a word with the profile: fewer leads are better than wrong ones.
        scored_by_tier = {
            tier: [item for item in items if item.fit_score >= MIN_FIT] for tier, items in scored_by_tier.items()
        }

        def _add(item: _ScoredLead) -> bool:
            norm_name = item.matched.company_name.strip().lower()
            if item.matched.id in selected_ids or norm_name in selected_names:
                return False
            selected.append(item)
            selected_ids.add(item.matched.id)
            selected_names.add(norm_name)
            breakdown[item.matched.tier] += 1
            return True

        # Pass 1: fill each tier up to its quota using only positive-fit leads.
        for tier in self.tiers:
            quota = quotas[tier]
            positive_candidates = [
                c
                for c in scored_by_tier[tier]
                if c.fit_score > 0.0
                and c.matched.id not in selected_ids
                and c.matched.company_name.strip().lower() not in selected_names
            ]
            picked = self._pick_diverse_for_tier(
                positive_candidates, quota, allow_zero_fit=False
            )
            for item in picked:
                _add(item)

        # Pass 2: backfill remaining slots from positive-fit leads across tiers.
        if len(selected) < total_leads:
            for tier in self.tiers:
                for item in scored_by_tier[tier]:
                    if len(selected) >= total_leads:
                        break
                    if item.fit_score > 0.0:
                        _add(item)

        # Interleave final selection round-robin across categories so top results show variety.
        selected = self._pick_diverse_for_tier(
            sorted(selected, key=lambda item: item.overall_score, reverse=True),
            len(selected),
            min_fit_for_diversity=0.0,
            allow_zero_fit=True,
        )
        return selected, breakdown

    @staticmethod
    def _pick_diverse_for_tier(
        candidates: list[_ScoredLead],
        quota: int,
        min_fit_for_diversity: float = 0.2,
        allow_zero_fit: bool = True,
    ) -> list[_ScoredLead]:
        """Select up to `quota` unique leads round-robin across relevant categories."""
        if quota <= 0 or not candidates:
            return []

        eligible = candidates if allow_zero_fit else [c for c in candidates if c.fit_score > 0.0]
        if not eligible:
            return []

        relevant = [c for c in eligible if c.fit_score >= min_fit_for_diversity]
        pool = relevant if len(relevant) >= quota else eligible

        buckets: dict[str, list[_ScoredLead]] = {}
        for item in pool:
            buckets.setdefault(item.matched.category, []).append(item)

        # Order categories by their highest-scoring lead first.
        ordered_cats = sorted(
            buckets.keys(),
            key=lambda cat: buckets[cat][0].overall_score,
            reverse=True,
        )

        picked: list[_ScoredLead] = []
        picked_ids: set[str] = set()
        picked_names: set[str] = set()
        while len(picked) < quota:
            added_this_round = False
            for cat in ordered_cats:
                if len(picked) >= quota:
                    break
                while buckets[cat]:
                    item = buckets[cat].pop(0)
                    norm_name = item.matched.company_name.strip().lower()
                    if item.matched.id not in picked_ids and norm_name not in picked_names:
                        picked.append(item)
                        picked_ids.add(item.matched.id)
                        picked_names.add(norm_name)
                        added_this_round = True
                        break
            if not added_this_round:
                break

        # If pool had fewer than quota, backfill from remaining eligible candidates by score.
        if len(picked) < quota:
            for item in eligible:
                if len(picked) >= quota:
                    break
                norm_name = item.matched.company_name.strip().lower()
                if item.matched.id not in picked_ids and norm_name not in picked_names:
                    picked.append(item)
                    picked_ids.add(item.matched.id)
                    picked_names.add(norm_name)

        return picked

    @staticmethod
    def _clamp_score(val: Any, default: float) -> float:
        try:
            num = float(val)
            if not math.isfinite(num):
                return default
            return round(max(0.0, min(1.0, num)), 3)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _parse_json(text: str) -> Any:
        text = text.strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*", "", text)
            text = re.sub(r"\s*```$", "", text)
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            match = re.search(r"\{.*\}", text, flags=re.DOTALL)
            if match:
                try:
                    return json.loads(match.group(0))
                except json.JSONDecodeError:
                    return None
        return None
