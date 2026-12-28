"""Dedicated Glass-Box XAI engines for Silver+, promoted Silver->Gold, and signal-promoted leads."""

from __future__ import annotations

import math

from agents.scorer.evidence import EvidenceRegistry, is_company_email
from agents.scorer.schemas import (
    CounterfactualHint,
    FeatureContribution,
    NeedRubric,
    OutputLanguage,
    PromotionXAI,
    ScoreBreakdown,
    ScoreReason,
    ScorerLeadInput,
    SignalLiftItem,
    XAIExplanation,
)
from agents.scorer.silver import EstimatedScale, estimate_company_scale, has_corporate_domain
from agents.scorer.weights import WeightProfile, silver_weight_profile
from agents.scorer.xai_engine import (
    XAIEngine,
    _TIMING_SIGNAL_TYPES,
    _cap_positive_group,
)

# (estimated_scale, client_scale_tier) -> size ratio in [0, 1]
_SCALE_COMPATIBILITY: dict[tuple[str, str], float] = {
    ("mid_enterprise", "enterprise"): 0.90,
    ("mid_enterprise", "mid_market"): 0.95,
    ("mid_enterprise", "sme"): 0.80,
    ("sme", "enterprise"): 0.65,
    ("sme", "mid_market"): 0.85,
    ("sme", "sme"): 0.95,
    ("micro_sme", "enterprise"): 0.20,
    ("micro_sme", "mid_market"): 0.45,
    ("micro_sme", "sme"): 0.85,
}

# Scale-adaptive reachability sub-weights summing to 15.0
_REACH_WEIGHTS: dict[str, tuple[float, float, float]] = {
    "micro_sme": (13.0, 1.0, 1.0),       # phone-only workshops are NOT penalized
    "sme": (7.0, 5.0, 3.0),
    "mid_enterprise": (5.0, 5.0, 5.0),
}


def _collect_signal_lift(
    contributions: list[FeatureContribution],
    registry: EvidenceRegistry,
) -> list[SignalLiftItem]:
    items: list[SignalLiftItem] = []
    for c in contributions:
        if c.dimension != "timing" or c.points <= 0 or not c.evidence_ids:
            continue
        ev_recs = [registry.get(eid) for eid in c.evidence_ids]
        ev_recs = [r for r in ev_recs if r is not None]
        if not ev_recs:
            continue
        total_w = sum(max(r.recency_weight, 0.01) for r in ev_recs)
        for rec in ev_recs:
            share = c.points * (max(rec.recency_weight, 0.01) / total_w)
            items.append(
                SignalLiftItem(
                    signal_type=rec.signal_type,
                    observed_date=rec.observed_date,
                    recency_weight=rec.recency_weight,
                    points=round(share, 2),
                    quote=rec.claim[:300],
                    source_url=rec.source_url,
                )
            )
    items.sort(key=lambda x: x.points, reverse=True)
    return items


def attach_promotion_xai(
    *,
    lead: ScorerLeadInput,
    breakdown: ScoreBreakdown,
    xai: XAIExplanation,
    registry: EvidenceRegistry,
    weights: WeightProfile,
    lang: OutputLanguage = "en",
    lead_tier: str = "gold",
    estimated_scale: EstimatedScale | None = None,
    cap_applied: bool = False,
) -> PromotionXAI:
    """Attach signal-lift and promotion explainability metadata onto `xai.promotion`."""
    signal_pts = round(max(0.0, float(breakdown.timing)), 2)
    raw_without = max(0.0, min(100.0, xai.raw_score - breakdown.timing))
    score_without = min(weights.score_cap, int(round(raw_without)))
    band_without = weights.band_for(score_without)
    band_now = weights.band_for(xai.final_score)
    band_lifted = (signal_pts > 0) and (band_now != band_without)
    verified_signals = _collect_signal_lift(xai.feature_contributions, registry) if signal_pts > 0 else []

    if lead_tier == "silver_plus":
        xai_track = "silver_plus"
        summary = (
            f"سجل فضي (بيانات جزئية) بمقياس تقديري {estimated_scale or 'sme'}؛ الحد الأقصى للدرجة {weights.score_cap}."
            if lang == "ar"
            else f"Silver+ partial-data record (estimated scale: {estimated_scale or 'sme'}); score capped at {weights.score_cap}."
        )
        if signal_pts > 0:
            summary += (
                f" (+{signal_pts:.1f} نقطة من إشارات الشراء)"
                if lang == "ar"
                else f" (+{signal_pts:.1f} pts from verified buying signals)"
            )
        promo = PromotionXAI(
            xai_track=xai_track,
            lead_tier="silver_plus",
            estimated_scale=estimated_scale,
            score_cap=weights.score_cap,
            cap_applied=cap_applied,
            promoted_from_silver=False,
            promotion_summary=summary,
            signal_boost_points=signal_pts,
            score_without_signals=score_without,
            band_without_signals=band_without,
            band_lifted_by_signals=band_lifted,
            verified_signals=verified_signals,
        )
    elif lead.promoted_from_silver:
        delta = (xai.final_score - lead.previous_score) if lead.previous_score is not None else None
        if lang == "ar":
            parts = ["تمت الترقية من فضي إلى ذهبي بعد إثراء البيانات ورفع سقف الـ 69 نقطة."]
            if lead.previous_score is not None:
                parts.append(f"الدرجة تغيرت من {lead.previous_score} إلى {xai.final_score} ({delta:+d}).")
            if signal_pts > 0:
                parts.append(f"إشارات الشراء الموثقة أضافت +{signal_pts:.1f} نقطة.")
            summary = " ".join(parts)
        else:
            parts = ["Promoted from Silver+ to Gold after enrichment unlocked the 69-pt ceiling."]
            if lead.previous_score is not None:
                parts.append(f"Score moved {lead.previous_score} -> {xai.final_score} ({delta:+d}).")
            if signal_pts > 0:
                parts.append(f"Verified buying signals contributed +{signal_pts:.1f} pts.")
            summary = " ".join(parts)
        promo = PromotionXAI(
            xai_track="promoted_gold",
            lead_tier="gold",
            estimated_scale=lead.estimated_scale,
            score_cap=weights.score_cap,
            cap_applied=False,
            promoted_from_silver=True,
            previous_tier="silver_plus",
            previous_score=lead.previous_score,
            previous_band=lead.previous_band,
            score_delta=delta,
            promotion_summary=summary,
            signal_boost_points=signal_pts,
            score_without_signals=score_without,
            band_without_signals=band_without,
            band_lifted_by_signals=band_lifted,
            verified_signals=verified_signals,
        )
    elif signal_pts > 0:
        if lang == "ar":
            summary = f"رفعت إشارات الشراء الموثقة الدرجة بمقدار +{signal_pts:.1f} نقطة ({score_without} → {xai.final_score})."
            if band_lifted:
                summary += f" ارتفع التصنيف من {band_without} إلى {band_now}."
        else:
            summary = f"Verified buying signals lifted score by +{signal_pts:.1f} pts ({score_without} -> {xai.final_score})."
            if band_lifted:
                summary += f" Band lifted from {band_without} to {band_now}."
        promo = PromotionXAI(
            xai_track="signal_promoted",
            lead_tier="gold",
            estimated_scale=lead.estimated_scale,
            score_cap=weights.score_cap,
            cap_applied=False,
            promoted_from_silver=False,
            promotion_summary=summary,
            signal_boost_points=signal_pts,
            score_without_signals=score_without,
            band_without_signals=band_without,
            band_lifted_by_signals=band_lifted,
            verified_signals=verified_signals,
        )
    else:
        promo = PromotionXAI(
            xai_track="gold",
            lead_tier="gold",
            estimated_scale=lead.estimated_scale,
            score_cap=weights.score_cap,
            cap_applied=False,
            promoted_from_silver=False,
            promotion_summary="",
            signal_boost_points=0.0,
            score_without_signals=xai.final_score,
            band_without_signals=band_now,
            band_lifted_by_signals=False,
            verified_signals=[],
        )

    xai.promotion = promo
    return promo


class SilverXAIEngine(XAIEngine):
    """Scale-adaptive Glass-Box XAI engine for Silver+ partial-data leads (capped at 69)."""

    def __init__(self, weights: WeightProfile | None = None):
        super().__init__(weights=weights or silver_weight_profile())

    def evaluate(
        self,
        *,
        lead: ScorerLeadInput,
        rubric: NeedRubric,
        registry: EvidenceRegistry,
        fit,
        has_valid_phone: bool,
        has_valid_email: bool,
        has_valid_website: bool,
    ) -> tuple[ScoreBreakdown, XAIExplanation, list[ScoreReason]]:
        w = self.weights
        contributions: list[FeatureContribution] = []
        missing_evidence: list[str] = []

        if lead.estimated_scale is not None:
            scale: EstimatedScale = lead.estimated_scale
            scale_reasons = ["stored_estimate"]
        else:
            scale, scale_reasons = estimate_company_scale(
                {
                    "company_name": lead.company_name,
                    "domain": lead.domain,
                    "website": lead.website,
                    "email": lead.email,
                },
                source_count=max(1, len(registry.distinct_domains())),
            )

        # 1. Category + Name Fit (0 .. 40.0)
        direct_ratio = max(0.0, min(1.0, fit.direct_offering_match))
        seg_ratio = max(0.0, min(1.0, fit.segment_alignment))
        geo_ratio, geo_rationale = self._geography_ratio(lead, rubric)

        pf_group = [
            self._make_contribution(
                feature="product_fit.direct_offering_match",
                dimension="product_fit",
                raw_value=direct_ratio,
                weight=w.direct_offering_match_weight,
                points=direct_ratio * w.direct_offering_match_weight,
                evidence_ids=fit.evidence_ids,
                rationale=(
                    f"Matched industry/name indicators: {', '.join(fit.matched_indicators[:5])}"
                    if fit.matched_indicators
                    else "Matched by Silver+ industry category (no description yet)"
                ),
            ),
            self._make_contribution(
                feature="product_fit.segment_alignment",
                dimension="product_fit",
                raw_value=seg_ratio,
                weight=w.segment_alignment_weight,
                points=seg_ratio * w.segment_alignment_weight,
                evidence_ids=fit.evidence_ids,
                rationale=f"Silver+ industry '{lead.industry or 'unknown'}' alignment with buyer segments",
            ),
            self._make_contribution(
                feature="product_fit.geography_fit",
                dimension="product_fit",
                raw_value=geo_ratio,
                weight=w.geography_fit_weight,
                points=geo_ratio * w.geography_fit_weight,
                rationale=geo_rationale,
            ),
        ]
        product_fit_total = _cap_positive_group(pf_group, w.product_fit_max)
        contributions.extend(pf_group)

        # 2. Timing Signals (0 .. 20.0)
        timing_records = [
            r for r in registry.records()
            if r.signal_type in _TIMING_SIGNAL_TYPES and r.recency_weight > 0.0
        ]
        timing_baseline = float(w.baseline_points.get("timing.signals", 0.0))
        timing_group: list[FeatureContribution] = []
        if not timing_records:
            timing_group.append(
                self._make_contribution(
                    feature="timing.signals",
                    dimension="timing",
                    raw_value=0.0,
                    weight=w.timing_max,
                    points=0.0,
                    baseline_override=timing_baseline,
                    rationale="No verified timing signals observed yet (Silver+ partial record)",
                )
            )
            missing_evidence.append(
                "لا توجد إشارات توقيت حديثة (توسع / توظيف / مناقصة)"
                if rubric.output_language == "ar"
                else "No verified timing signals (expansion, hiring, tender, or launch)"
            )
        else:
            per_type_pts: dict[str, float] = {}
            per_type_ev: dict[str, list[str]] = {}
            per_type_decays: dict[str, list[float]] = {}
            per_type_dates: dict[str, list[str]] = {}
            sorted_recs = sorted(
                timing_records,
                key=lambda r: (w.timing_weights.get(r.signal_type, 5.0) * r.recency_weight),
                reverse=True,
            )
            seen_counts: dict[str, int] = {}
            for rec in sorted_recs:
                st = rec.signal_type
                base_w = w.timing_weights.get(st, 5.0)
                cnt = seen_counts.get(st, 0)
                seen_counts[st] = cnt + 1
                mult = 1.0 if cnt == 0 else (0.5 if cnt == 1 else 0.25)
                pts = base_w * rec.recency_weight * mult
                per_type_pts[st] = per_type_pts.get(st, 0.0) + pts
                per_type_ev.setdefault(st, []).append(rec.evidence_id)
                per_type_decays.setdefault(st, []).append(rec.recency_weight)
                per_type_dates.setdefault(st, []).append(rec.observed_date or "undated")

            ordered_types = sorted(per_type_pts.keys(), key=lambda st: per_type_pts[st], reverse=True)
            for idx, st in enumerate(ordered_types):
                base_w = w.timing_weights.get(st, 5.0)
                pts = per_type_pts[st]
                decays = per_type_decays[st]
                avg_decay = sum(decays) / len(decays)
                dates_str = ", ".join(per_type_dates[st][:2])
                timing_group.append(
                    self._make_contribution(
                        feature=f"timing.{st}",
                        dimension="timing",
                        raw_value=min(1.0, pts / max(base_w, 1e-6)),
                        weight=base_w,
                        points=pts,
                        baseline_override=timing_baseline if idx == 0 else 0.0,
                        recency_weight=avg_decay,
                        evidence_ids=per_type_ev[st],
                        rationale=f"{len(per_type_ev[st])} {st} signal(s) ({dates_str}, decay={avg_decay:.2f})",
                    )
                )

        timing_total = _cap_positive_group(timing_group, w.timing_max)
        contributions.extend(timing_group)

        # 3. Proxy Scale Capacity Fit (0 .. 15.0)
        size_ratio = _SCALE_COMPATIBILITY.get((scale, rubric.scale_tier), 0.5)
        size_group = [
            self._make_contribution(
                feature="size.capacity_fit",
                dimension="size",
                raw_value=size_ratio,
                weight=w.size_max,
                points=size_ratio * w.size_max,
                rationale=f"Proxy scale '{scale}' vs client tier '{rubric.scale_tier}' (unconfirmed; {', '.join(scale_reasons[:3])})",
            )
        ]
        size_total = _cap_positive_group(size_group, w.size_max)
        contributions.extend(size_group)

        # 4. Scale-Adaptive Reachability (0 .. 15.0) — corporate domains only
        corp_web = bool(has_valid_website and has_corporate_domain(lead.domain, lead.website))
        ph_w, em_w, web_w = _REACH_WEIGHTS[scale]
        reach_group = [
            self._make_contribution(
                feature="reachability.phone",
                dimension="reachability",
                raw_value=1.0 if has_valid_phone else 0.0,
                weight=ph_w,
                points=ph_w if has_valid_phone else 0.0,
                rationale=(
                    f"Verified phone present (weighted for {scale})"
                    if has_valid_phone
                    else "Company phone missing or invalid"
                ),
            ),
            self._make_contribution(
                feature="reachability.email",
                dimension="reachability",
                raw_value=1.0 if has_valid_email else 0.0,
                weight=em_w,
                points=em_w if has_valid_email else 0.0,
                rationale=(
                    f"Verified company email present (weighted for {scale})"
                    if has_valid_email
                    else ("Optional for micro_sme" if scale == "micro_sme" else "Company email missing")
                ),
            ),
            self._make_contribution(
                feature="reachability.website",
                dimension="reachability",
                raw_value=1.0 if corp_web else 0.0,
                weight=web_w,
                points=web_w if corp_web else 0.0,
                rationale=(
                    "Corporate non-social website present"
                    if corp_web
                    else ("Optional for micro_sme" if scale == "micro_sme" else "Corporate website missing or social-only")
                ),
            ),
        ]
        reachability_total = _cap_positive_group(reach_group, w.reachability_max)
        contributions.extend(reach_group)

        # 5. Scale-Adaptive Confidence & Completeness (0 .. 10.0)
        distinct_domains = len(registry.distinct_domains())
        domain_ratio = min(1.0, distinct_domains / 2.0)  # Silver+ gets full credit at 2 independent sources
        if scale == "micro_sme":
            checks = (bool(lead.company_name), bool(lead.industry), bool(lead.country), has_valid_phone)
        elif scale == "sme":
            checks = (bool(lead.industry), bool(lead.city), has_valid_phone or has_valid_email, corp_web or has_valid_email)
        else:
            checks = (bool(lead.industry), corp_web, has_valid_phone, has_valid_email or is_company_email(lead.email))
        completeness_parts = sum(1 for flag in checks if flag)
        comp_ratio = completeness_parts / len(checks)
        missing_evidence.append(
            "وصف الموقع الرسمي غير متاح بعد (سجل فضي)"
            if rubric.output_language == "ar"
            else "Official website description not yet enriched (Silver+ record)"
        )

        conf_group = [
            self._make_contribution(
                feature="confidence.source_diversity",
                dimension="confidence",
                raw_value=domain_ratio,
                weight=w.source_diversity_weight,
                points=domain_ratio * w.source_diversity_weight,
                rationale=f"{distinct_domains} independent verified source domain(s) (Silver+ target: 2)",
            ),
            self._make_contribution(
                feature="confidence.completeness",
                dimension="confidence",
                raw_value=comp_ratio,
                weight=w.completeness_weight,
                points=comp_ratio * w.completeness_weight,
                rationale=f"Scale-adaptive completeness for '{scale}': {completeness_parts}/{len(checks)} essential fields",
            ),
        ]
        confidence_total = _cap_positive_group(conf_group, w.confidence_max)
        contributions.extend(conf_group)

        # 6. Negative Signals (-40.0 .. 0.0)
        neg = fit.negative
        neg_baseline = float(w.baseline_points.get("negative.penalties", 0.0))
        flag_map = [
            ("competitor", neg.is_competitor, "Direct competitor to client offering"),
            ("inactive", neg.is_inactive, "Closed or inactive business status"),
            ("in_house", neg.is_in_house, "Produces offering in-house"),
            ("non_b2b", neg.is_non_b2b, "Consumer/retail/non-B2B mismatch"),
            ("reseller_only", neg.is_reseller_only, "Reseller-only business model"),
            ("incumbent_risk", neg.incumbent_risk, "Likely locked into incumbent supplier"),
        ]
        active_flags = [(k, desc) for k, active, desc in flag_map if active]
        neg_group: list[FeatureContribution] = []
        if not active_flags:
            neg_group.append(
                self._make_contribution(
                    feature="negative.penalties",
                    dimension="negative",
                    raw_value=0.0,
                    weight=-w.negative_max_penalty,
                    points=0.0,
                    baseline_override=neg_baseline,
                    rationale="No negative signals detected",
                )
            )
        else:
            for idx, (key, desc) in enumerate(active_flags):
                pen = float(w.negative_penalties.get(key, 0.0))
                neg_group.append(
                    self._make_contribution(
                        feature=f"negative.{key}",
                        dimension="negative",
                        raw_value=1.0,
                        weight=pen,
                        points=pen,
                        baseline_override=neg_baseline if idx == 0 else 0.0,
                        evidence_ids=neg.evidence_ids,
                        rationale=desc,
                    )
                )
        raw_neg = sum(c.points for c in neg_group)
        if raw_neg < -w.negative_max_penalty and raw_neg < 0:
            ratio = w.negative_max_penalty / abs(raw_neg)
            running = 0.0
            for idx, c in enumerate(neg_group):
                if idx == len(neg_group) - 1:
                    scaled = round(-w.negative_max_penalty - running, 4)
                else:
                    scaled = round(c.points * ratio, 4)
                    running += scaled
                c.points = scaled
                c.shap_delta = round(c.points - c.baseline_points, 4)
        neg_total = round(sum(c.points for c in neg_group), 4)
        contributions.extend(neg_group)

        breakdown = ScoreBreakdown(
            product_fit=round(product_fit_total, 2),
            timing=round(timing_total, 2),
            size=round(size_total, 2),
            reachability=round(reachability_total, 2),
            confidence=round(confidence_total, 2),
            negative=round(neg_total, 2),
        )
        raw_score = round(sum(c.points for c in contributions), 4)
        base_score = round(sum(c.baseline_points for c in contributions), 4)
        dim_sum = product_fit_total + timing_total + size_total + reachability_total + confidence_total + neg_total
        assert math.isclose(raw_score, dim_sum, abs_tol=1e-2)
        assert math.isclose(sum(c.shap_delta for c in contributions), raw_score - base_score, abs_tol=1e-2)

        uncapped_score = int(round(max(0.0, min(100.0, raw_score))))
        final_score = min(w.score_cap, uncapped_score)
        cap_applied = uncapped_score > w.score_cap
        confidence_score = round(max(0.0, min(1.0, confidence_total / w.confidence_max)), 3) if w.confidence_max > 0 else 0.0

        verified_reasons, dropped_count = self.verify_reasons(fit.candidate_reasons, registry)

        pos_drivers = [
            f"{c.feature} (+{c.points:.1f})"
            for c in sorted(contributions, key=lambda item: item.points, reverse=True)
            if c.dimension != "negative" and c.points > 0
        ][:3]
        neg_drivers = [
            f"{c.feature} ({c.points:.1f})"
            for c in sorted(contributions, key=lambda item: item.points)
            if c.points < 0
        ]

        counterfactuals = [
            CounterfactualHint(
                target_band="hot",
                points_needed=round(float(max(1, w.hot_threshold - final_score)), 1),
                actionable_changes=[
                    (
                        "إثراء وصف الشركة من الموقع الرسمي للترقية إلى ذهبي وفتح سقف الـ 69 نقطة"
                        if rubric.output_language == "ar"
                        else "Enrich official website description to promote Silver+ -> Gold and unlock the 69-pt ceiling"
                    ),
                    (
                        "إضافة إشارة شراء حديثة وموثقة (توسع / مناقصة / توظيف)"
                        if rubric.output_language == "ar"
                        else "Add a verified recent buying signal (expansion, tender, or hiring)"
                    ),
                ],
            )
        ]

        xai = XAIExplanation(
            base_score=base_score,
            raw_score=raw_score,
            final_score=final_score,
            confidence_score=confidence_score,
            feature_contributions=contributions,
            top_positive_drivers=pos_drivers,
            top_negative_drivers=neg_drivers,
            counterfactuals=counterfactuals,
            missing_evidence=missing_evidence,
            dropped_unverified_claims=dropped_count,
            weight_profile_version=w.version,
        )
        attach_promotion_xai(
            lead=lead,
            breakdown=breakdown,
            xai=xai,
            registry=registry,
            weights=w,
            lang=rubric.output_language,
            lead_tier="silver_plus",
            estimated_scale=scale,
            cap_applied=cap_applied,
        )
        return breakdown, xai, verified_reasons
