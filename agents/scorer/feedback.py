"""Phase 4: Outcome feedback storage (JSONL + PostgreSQL) and interpretable L2-regularized weight calibration."""

from __future__ import annotations

import json
import logging
import math
import os
import threading
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

from agents.scorer.schemas import CalibrationReport, LeadOutcome
from agents.scorer.weights import WeightProfile

load_dotenv()
logger = logging.getLogger("jusoor.scorer.feedback")

OUTCOME_TARGETS: dict[str, float] = {
    "deal": 1.0,
    "quote": 0.85,
    "meeting": 0.75,
    "replied": 0.45,
    "contacted": 0.25,
    "not_interested": 0.0,
}

CALIBRATABLE_DIMENSIONS: tuple[str, ...] = (
    "product_fit",
    "timing",
    "size",
    "reachability",
    "confidence",
)


def _sigmoid(z: float) -> float:
    if z >= 0:
        ez = math.exp(-min(z, 60.0))
        return 1.0 / (1.0 + ez)
    ez = math.exp(max(z, -60.0))
    return ez / (1.0 + ez)


def precision_at_k(labels: list[float], scores: list[float], k: int = 10) -> float:
    """Fraction of top-k ranked leads with positive outcome (`label >= 0.5`)."""
    if not labels or not scores:
        return 0.0
    paired = sorted(zip(scores, labels), key=lambda x: x[0], reverse=True)[:k]
    if not paired:
        return 0.0
    hits = sum(1 for _, label in paired if label >= 0.5)
    return round(hits / len(paired), 4)


def ndcg_at_k(labels: list[float], scores: list[float], k: int = 10) -> float:
    """Normalized Discounted Cumulative Gain at k."""
    if not labels or not scores:
        return 0.0
    paired = sorted(zip(scores, labels), key=lambda x: x[0], reverse=True)[:k]
    dcg = sum(((2.0 ** label - 1.0) / math.log2(idx + 2)) for idx, (_, label) in enumerate(paired))
    ideal = sorted(labels, reverse=True)[:k]
    idcg = sum(((2.0 ** label - 1.0) / math.log2(idx + 2)) for idx, label in enumerate(ideal))
    if idcg <= 0:
        return 0.0
    return round(dcg / idcg, 4)


class FeedbackStore:
    """Local JSONL store for recording and replaying client lead outcomes."""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def record(self, outcome: LeadOutcome) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(outcome.model_dump_json() + "\n")

    def load(self, sector: str | None = None) -> list[LeadOutcome]:
        if not self.path.exists():
            return []
        outcomes: list[LeadOutcome] = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            item = LeadOutcome.model_validate_json(line)
            if sector is None or item.sector == sector:
                outcomes.append(item)
        return outcomes


class PostgresFeedbackStore:
    """Optional PostgreSQL store for `analytics.scorer_outcomes` (lazy `import psycopg`)."""

    def __init__(self, dsn: str | None = None):
        self.dsn = dsn if dsn is not None else os.getenv("JUSOOR_PG_DSN", "")
        self._conn = None
        self._lock = threading.Lock()
        self._ready = False
        if not self.dsn:
            return
        try:
            import psycopg  # type: ignore[import-not-found]
        except ImportError:
            logger.info("psycopg not installed; PostgresFeedbackStore inactive.")
            return
        try:
            self._conn = psycopg.connect(self.dsn, autocommit=True)
            reg = self._conn.execute("SELECT to_regclass('analytics.scorer_outcomes')").fetchone()
            self._ready = bool(reg and reg[0])
        except Exception as exc:
            logger.warning("PostgresFeedbackStore unavailable (%s).", type(exc).__name__)
            self._ready = False

    def __enter__(self) -> PostgresFeedbackStore:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    @property
    def is_ready(self) -> bool:
        return self._conn is not None and self._ready

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None
                self._ready = False

    def record(self, outcome: LeadOutcome, *, user_id: str | None = None) -> bool:
        if not self.is_ready or self._conn is None:
            return False
        try:
            with self._lock:
                if self._conn is None:
                    return False
                self._conn.execute(
                    """
                    INSERT INTO analytics.scorer_outcomes (company_key, user_id, sector, outcome, reason, feature_vector, recorded_at)
                    VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s)
                    """,
                    (
                        outcome.company_id,
                        user_id,
                        outcome.sector,
                        outcome.outcome,
                        outcome.reason,
                        json.dumps(outcome.feature_vector),
                        outcome.recorded_at,
                    ),
                )
            return True
        except Exception as exc:
            logger.warning("Failed to insert scorer outcome into Postgres (%s).", type(exc).__name__)
            return False

    def load(
        self,
        sector: str | None = None,
        *,
        user_id: str | None = None,
        min_client_samples: int = 10,
    ) -> list[LeadOutcome]:
        min_client_samples = max(1, int(min_client_samples))
        if not self.is_ready or self._conn is None:
            return []
        try:
            with self._lock:
                if self._conn is None:
                    return []
                rows = []
                if user_id is not None:
                    if sector is None:
                        client_rows = self._conn.execute(
                            """
                            SELECT company_key, sector, outcome, reason, feature_vector, recorded_at
                            FROM analytics.scorer_outcomes
                            WHERE user_id = %s
                            ORDER BY recorded_at ASC
                            """,
                            (user_id,),
                        ).fetchall()
                    else:
                        client_rows = self._conn.execute(
                            """
                            SELECT company_key, sector, outcome, reason, feature_vector, recorded_at
                            FROM analytics.scorer_outcomes
                            WHERE user_id = %s AND sector = %s
                            ORDER BY recorded_at ASC
                            """,
                            (user_id, sector),
                        ).fetchall()
                    if len(client_rows) >= min_client_samples:
                        rows = client_rows
                if not rows:
                    if sector is None:
                        rows = self._conn.execute(
                            """
                            SELECT company_key, sector, outcome, reason, feature_vector, recorded_at
                            FROM analytics.scorer_outcomes
                            ORDER BY recorded_at ASC
                            """
                        ).fetchall()
                    else:
                        rows = self._conn.execute(
                            """
                            SELECT company_key, sector, outcome, reason, feature_vector, recorded_at
                            FROM analytics.scorer_outcomes
                            WHERE sector = %s
                            ORDER BY recorded_at ASC
                            """,
                            (sector,),
                        ).fetchall()
        except Exception as exc:
            logger.warning("Failed to load scorer outcomes from Postgres (%s).", type(exc).__name__)
            return []

        results: list[LeadOutcome] = []
        for key, sec, out, reason, fvec, rec_at in rows:
            results.append(
                LeadOutcome(
                    company_id=str(key),
                    sector=str(sec),
                    outcome=out,
                    reason=reason,
                    feature_vector=dict(fvec or {}),
                    recorded_at=rec_at.isoformat() if hasattr(rec_at, "isoformat") else str(rec_at),
                )
            )
        return results


class WeightCalibrator:
    """Interpretable L2-regularized logistic regression calibrator producing bounded `WeightProfile` updates."""

    def __init__(self, *, learning_rate: float = 0.25, l2_penalty: float = 0.35, epochs: int = 250):
        self.learning_rate = learning_rate
        self.l2_penalty = l2_penalty
        self.epochs = epochs

    def fit(
        self,
        outcomes: list[LeadOutcome],
        base_profile: WeightProfile | None = None,
        *,
        sector: str = "general",
        new_version: str | None = None,
    ) -> tuple[WeightProfile, CalibrationReport]:
        """Re-fit the 5 positive dimension caps from labeled outcomes while keeping sum == 100.0."""
        profile = (base_profile or WeightProfile()).model_copy(deep=True)
        prev_version = profile.version
        weights_before = {
            "product_fit": profile.product_fit_max,
            "timing": profile.timing_max,
            "size": profile.size_max,
            "reachability": profile.reachability_max,
            "confidence": profile.confidence_max,
        }

        usable = [o for o in outcomes if o.feature_vector]
        labels = [OUTCOME_TARGETS.get(o.outcome, 0.0) for o in usable]
        pos_count = sum(1 for y in labels if y >= 0.5)
        neg_count = len(labels) - pos_count

        if len(usable) < 4 or pos_count == 0 or neg_count == 0:
            report = CalibrationReport(
                previous_version=prev_version,
                new_version=prev_version,
                sector=sector,
                samples_used=len(usable),
                positive_samples=pos_count,
                negative_samples=neg_count,
                weights_before=weights_before,
                weights_after=dict(weights_before),
                weight_deltas={k: 0.0 for k in CALIBRATABLE_DIMENSIONS},
                feature_importance=[],
            )
            return profile, report

        # Normalize each dimension feature into [0, 1] using prior caps, then center around its mean
        xs: list[list[float]] = []
        for o in usable:
            row = [
                max(0.0, min(1.0, float(o.feature_vector.get(dim, 0.0)) / max(weights_before[dim], 1.0)))
                for dim in CALIBRATABLE_DIMENSIONS
            ]
            xs.append(row)

        n_dims = len(CALIBRATABLE_DIMENSIONS)
        n = float(len(xs))
        means = [sum(row[j] for row in xs) / n for j in range(n_dims)]
        zs = [[row[j] - means[j] for j in range(n_dims)] for row in xs]

        # Fit L2-regularized log-odds deltas theta_j on centered features (constant features stay at theta_j = 0)
        theta = [0.0] * n_dims
        bias = 0.0
        for _ in range(self.epochs):
            grad_t = [0.0] * n_dims
            grad_bias = 0.0
            for z_row, y in zip(zs, labels):
                pred = _sigmoid(bias + sum(t * z for t, z in zip(theta, z_row)))
                err = pred - y
                for j in range(n_dims):
                    grad_t[j] += err * z_row[j]
                grad_bias += err
            for j in range(n_dims):
                theta[j] -= self.learning_rate * (grad_t[j] / n + self.l2_penalty * theta[j])
                theta[j] = max(-2.0, min(2.0, theta[j]))
            bias -= self.learning_rate * (grad_bias / n)

        # Apply smooth bounded multiplicative adjustment around the prior caps, renormalized to sum == 100.0
        prior_list = [weights_before[d] for d in CALIBRATABLE_DIMENSIONS]
        alpha = 0.45
        adjusted = [
            max(5.0, min(45.0, p * math.exp(alpha * t)))
            for p, t in zip(prior_list, theta)
        ]
        scale = 100.0 / sum(adjusted)
        weights_after = {
            dim: round(val * scale, 2)
            for dim, val in zip(CALIBRATABLE_DIMENSIONS, adjusted)
        }
        # Fix rounding drift on product_fit
        drift = round(100.0 - sum(weights_after.values()), 2)
        weights_after["product_fit"] = round(weights_after["product_fit"] + drift, 2)

        scores_before = [sum(weights_before[d] * x[j] for j, d in enumerate(CALIBRATABLE_DIMENSIONS)) for x in xs]
        scores_after = [sum(weights_after[d] * x[j] for j, d in enumerate(CALIBRATABLE_DIMENSIONS)) for x in xs]

        # Scale sub-weights proportionally so exact additive caps stay consistent
        pf_ratio = weights_after["product_fit"] / max(profile.product_fit_max, 1e-6)
        timing_ratio = weights_after["timing"] / max(profile.timing_max, 1e-6)
        reach_ratio = weights_after["reachability"] / max(profile.reachability_max, 1e-6)
        conf_ratio = weights_after["confidence"] / max(profile.confidence_max, 1e-6)

        profile.version = new_version or f"v-cal-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"
        profile.sector = sector
        profile.product_fit_max = weights_after["product_fit"]
        profile.direct_offering_match_weight = round(profile.direct_offering_match_weight * pf_ratio, 3)
        profile.segment_alignment_weight = round(profile.segment_alignment_weight * pf_ratio, 3)
        profile.geography_fit_weight = round(profile.geography_fit_weight * pf_ratio, 3)
        profile.timing_max = weights_after["timing"]
        profile.timing_weights = {
            k: round(v * timing_ratio, 3) for k, v in profile.timing_weights.items()
        }
        profile.size_max = weights_after["size"]
        profile.reachability_max = weights_after["reachability"]
        profile.phone_weight = round(profile.phone_weight * reach_ratio, 3)
        profile.email_weight = round(profile.email_weight * reach_ratio, 3)
        profile.website_weight = round(profile.website_weight * reach_ratio, 3)
        profile.confidence_max = weights_after["confidence"]
        profile.source_diversity_weight = round(profile.source_diversity_weight * conf_ratio, 3)
        profile.completeness_weight = round(profile.completeness_weight * conf_ratio, 3)

        importance = sorted(
            [(dim, round(t, 4)) for dim, t in zip(CALIBRATABLE_DIMENSIONS, theta)],
            key=lambda kv: kv[1],
            reverse=True,
        )
        deltas = {d: round(weights_after[d] - weights_before[d], 2) for d in CALIBRATABLE_DIMENSIONS}

        report = CalibrationReport(
            previous_version=prev_version,
            new_version=profile.version,
            sector=sector,
            samples_used=len(usable),
            positive_samples=pos_count,
            negative_samples=neg_count,
            weights_before=weights_before,
            weights_after=weights_after,
            weight_deltas=deltas,
            feature_importance=importance,
            precision_at_10_before=precision_at_k(labels, scores_before, k=10),
            precision_at_10_after=precision_at_k(labels, scores_after, k=10),
            ndcg_at_10_before=ndcg_at_k(labels, scores_before, k=10),
            ndcg_at_10_after=ndcg_at_k(labels, scores_after, k=10),
        )
        return profile, report
