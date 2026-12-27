"""Evaluation & efficiency metrics for Agent 5 (`agents/scorer/PLAN.md` -> 'How we measure it')."""

from __future__ import annotations

import random
from typing import Any

from pydantic import BaseModel, Field

from agents.scorer.feedback import OUTCOME_TARGETS, ndcg_at_k, precision_at_k
from agents.scorer.schemas import LeadOutcome, ScorerResponse


class RankingEvalReport(BaseModel):
    """Ranking quality metrics comparing scored order against a random baseline."""

    k: int = 10
    evaluated_leads: int = 0
    precision_at_k: float = 0.0
    random_baseline_precision: float = 0.0
    lift_vs_random: float = 0.0
    ndcg_at_k: float = 0.0
    conversion_by_band: dict[str, float] = Field(default_factory=dict)


class EvidenceAuditItem(BaseModel):
    """Sampled reason exported for weekly human evidence-precision review."""

    company_id: str
    company_name: str
    rank: int
    category: str
    text: str
    source_url: str
    date: str | None = None
    is_fact_true: bool | None = None
    is_about_this_company: bool | None = None


def evaluate_ranking(
    response: ScorerResponse,
    outcomes: list[LeadOutcome],
    k: int = 10,
) -> RankingEvalReport:
    """Measure Precision@k, lift over random ordering, NDCG@k, and positive rate per band."""
    outcome_by_id = {o.company_id: o for o in outcomes}
    labels: list[float] = []
    scores: list[float] = []
    band_stats: dict[str, list[float]] = {"hot": [], "warm": [], "later": []}

    for lead in response.leads:
        outcome = outcome_by_id.get(lead.company_id)
        if outcome is None:
            continue
        target = OUTCOME_TARGETS.get(outcome.outcome, 0.0)
        labels.append(target)
        scores.append(float(lead.need_score))
        band_stats.setdefault(lead.band, []).append(1.0 if target >= 0.5 else 0.0)

    if not labels:
        return RankingEvalReport(k=k)

    p_at_k = precision_at_k(labels, scores, k=k)
    n_at_k = ndcg_at_k(labels, scores, k=k)
    base_rate = round(sum(1 for y in labels if y >= 0.5) / len(labels), 4)
    lift = round(p_at_k / base_rate, 3) if base_rate > 0 else 0.0

    conv_by_band = {
        band: round(sum(vals) / len(vals), 4)
        for band, vals in band_stats.items()
        if vals
    }

    return RankingEvalReport(
        k=k,
        evaluated_leads=len(labels),
        precision_at_k=p_at_k,
        random_baseline_precision=base_rate,
        lift_vs_random=lift,
        ndcg_at_k=n_at_k,
        conversion_by_band=conv_by_band,
    )


def sample_evidence_audit(
    response: ScorerResponse,
    sample_size: int = 20,
    seed: int = 42,
) -> list[EvidenceAuditItem]:
    """Draw a reproducible random sample of verified reasons for weekly human QA."""
    pool: list[EvidenceAuditItem] = []
    for lead in response.leads:
        for reason in lead.reasons:
            pool.append(
                EvidenceAuditItem(
                    company_id=lead.company_id,
                    company_name=lead.company_name,
                    rank=lead.rank,
                    category=reason.category,
                    text=reason.text,
                    source_url=reason.source_url,
                    date=reason.date,
                )
            )
    if sample_size <= 0 or not pool:
        return []
    if len(pool) <= sample_size:
        return pool
    rng = random.Random(seed)
    return rng.sample(pool, sample_size)


def compute_evidence_precision(items: list[EvidenceAuditItem]) -> dict[str, Any]:
    """Compute evidence precision across human-reviewed audit items."""
    reviewed = [
        it for it in items
        if it.is_fact_true is not None and it.is_about_this_company is not None
    ]
    if not reviewed:
        return {"total_items": len(items), "reviewed": 0, "correct": 0, "precision": 0.0}
    correct = sum(1 for it in reviewed if it.is_fact_true and it.is_about_this_company)
    return {
        "total_items": len(items),
        "reviewed": len(reviewed),
        "correct": correct,
        "precision": round(correct / len(reviewed), 4),
    }


def summarize_efficiency(response: ScorerResponse) -> dict[str, Any]:
    """Return normalized time, search, token, and cost efficiency metrics per scored lead."""
    t = response.run.telemetry
    scored = max(1, response.run.summary.get("scored", len(response.leads)))
    return {
        "duration_seconds": round(t.duration_seconds, 4),
        "seconds_per_lead": round(t.seconds_per_lead, 4),
        "searxng_queries": t.searxng_queries,
        "searxng_cache_hits": t.searxng_cache_hits,
        "queries_per_lead": round(t.searxng_queries / scored, 3) if response.leads else 0.0,
        "llm_calls": t.llm_calls,
        "llm_total_tokens": t.llm_total_tokens,
        "tokens_per_lead": round(t.llm_total_tokens / scored, 1) if response.leads else 0.0,
        "estimated_cost_usd": round(t.estimated_cost_usd, 6),
        "cost_per_lead_usd": round(t.estimated_cost_usd / scored, 6) if response.leads else 0.0,
    }
