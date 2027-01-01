"""Versioned weight configuration for Agent 5's additive Glass-Box scorer."""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, Field, model_validator

from agents.scorer.schemas import Band


def _default_timing_weights() -> dict[str, float]:
    return {
        "expansion": 16.0,
        "tender": 15.0,
        "new_product": 13.0,
        "hiring": 11.0,
        "regulation": 10.0,
        "funding": 10.0,
        "trade_show": 8.0,
        "ads": 6.0,
        "listed_company": 5.0,
        "news": 5.0,
    }


def _default_negative_penalties() -> dict[str, float]:
    return {
        "competitor": -40.0,
        "inactive": -40.0,
        "in_house": -30.0,
        "non_b2b": -25.0,
        "reseller_only": -15.0,
        "incumbent_risk": -3.0,
    }


def _default_baselines() -> dict[str, float]:
    """Neutral reference points per feature for exact Shapley-delta attribution."""
    return {
        "product_fit.direct_offering_match": 8.0,
        "product_fit.segment_alignment": 4.0,
        "product_fit.geography_fit": 2.5,
        "timing.signals": 0.0,
        "size.capacity_fit": 6.0,
        "reachability.phone": 2.0,
        "reachability.email": 2.0,
        "reachability.website": 1.0,
        "confidence.source_diversity": 3.0,
        "confidence.completeness": 2.0,
        "negative.penalties": 0.0,
    }


class WeightProfile(BaseModel):
    """Auditable, serializable scoring weights aligned with `agents/scorer/PLAN.md`."""

    version: str = "v1.0-default"
    sector: str = "general"

    # Dimension caps (sum of positive caps = 100.0)
    product_fit_max: float = 35.0
    timing_max: float = 30.0
    size_max: float = 15.0
    reachability_max: float = 10.0
    confidence_max: float = 10.0
    negative_max_penalty: float = 40.0  # magnitude; applied negatively in [-40, 0]

    # Product fit sub-weights (sum = 35.0)
    direct_offering_match_weight: float = 20.0
    segment_alignment_weight: float = 10.0
    geography_fit_weight: float = 5.0

    # Timing signals & recency decay
    timing_weights: dict[str, float] = Field(default_factory=_default_timing_weights)
    half_life_months: float = 12.0
    unknown_date_factor: float = 0.3
    min_recency_factor: float = 0.15
    max_signal_age_months: float = 24.0

    # Reachability sub-weights (sum = 10.0)
    phone_weight: float = 4.0
    email_weight: float = 4.0
    website_weight: float = 2.0

    # Confidence sub-weights (sum = 10.0)
    source_diversity_weight: float = 5.0
    completeness_weight: float = 5.0

    # Negative penalties (each negative, total clamped to -negative_max_penalty)
    negative_penalties: dict[str, float] = Field(default_factory=_default_negative_penalties)

    # Neutral baseline per feature for exact Shapley-style additive deltas
    baseline_points: dict[str, float] = Field(default_factory=_default_baselines)

    # Band thresholds & optional ceiling (100 for Gold, 69 for Silver+)
    hot_threshold: int = 75
    warm_threshold: int = 50
    score_cap: int = 100

    @model_validator(mode="after")
    def _validate_invariants(self) -> WeightProfile:
        if self.hot_threshold <= self.warm_threshold:
            raise ValueError("hot_threshold must be strictly greater than warm_threshold")
        if any(
            cap < 0
            for cap in (
                self.product_fit_max,
                self.timing_max,
                self.size_max,
                self.reachability_max,
                self.confidence_max,
                self.negative_max_penalty,
            )
        ):
            raise ValueError("Dimension caps and negative_max_penalty must be non-negative")
        return self

    def band_for(self, score: int) -> Band:
        if score >= self.hot_threshold:
            return "hot"
        if score >= self.warm_threshold:
            return "warm"
        return "later"

    def base_score(self) -> float:
        return round(sum(self.baseline_points.values()), 4)

    def save(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.model_dump_json(indent=2), encoding="utf-8")
        return target

    @classmethod
    def load(cls, path: str | Path) -> WeightProfile:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.model_validate(data)


def silver_weight_profile() -> WeightProfile:
    """Dedicated Silver+ scoring profile (40/20/15/15/10/-40), capped at 69 so Silver never outranks Gold."""
    return WeightProfile(
        version="v1.0-silver",
        sector="silver_plus",
        product_fit_max=40.0,
        timing_max=20.0,
        size_max=15.0,
        reachability_max=15.0,
        confidence_max=10.0,
        negative_max_penalty=40.0,
        direct_offering_match_weight=20.0,
        segment_alignment_weight=14.0,
        geography_fit_weight=6.0,
        unknown_date_factor=0.3,
        min_recency_factor=0.15,
        max_signal_age_months=24.0,
        phone_weight=7.0,
        email_weight=5.0,
        website_weight=3.0,
        source_diversity_weight=5.0,
        completeness_weight=5.0,
        baseline_points={
            "product_fit.direct_offering_match": 8.0,
            "product_fit.segment_alignment": 5.0,
            "product_fit.geography_fit": 2.5,
            "timing.signals": 0.0,
            "size.capacity_fit": 6.0,
            "reachability.phone": 4.0,
            "reachability.email": 2.0,
            "reachability.website": 1.0,
            "confidence.source_diversity": 2.5,
            "confidence.completeness": 2.5,
            "negative.penalties": 0.0,
        },
        hot_threshold=75,
        warm_threshold=50,
        score_cap=69,
    )
