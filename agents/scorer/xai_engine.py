"""Intrinsic Glass-Box XAI Engine: exact additive scoring, Shapley deltas, faithfulness, counterfactuals, and contrastive notes."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

from agents.scorer.evidence import (
    EvidenceRegistry,
    fold_text,
    normalize_country_code,
    scrub_pii_text,
)
from agents.scorer.schemas import (
    ConfidenceLevel,
    CounterfactualHint,
    FeatureContribution,
    NeedRubric,
    OutputLanguage,
    ScoreBreakdown,
    ScoreReason,
    ScoredLead,
    ScorerLeadInput,
    SignalType,
    XAIExplanation,
)
from agents.scorer.weights import WeightProfile

_SIZE_RANGE_SCORES: dict[str, float] = {
    "1-10": 0.25,
    "11-50": 0.45,
    "51-200": 0.70,
    "201-500": 0.85,
    "501-1000": 0.95,
    "1001-5000": 1.0,
    "5001+": 1.0,
}

_TIMING_SIGNAL_TYPES: frozenset[str] = frozenset({
    "expansion", "tender", "new_product", "hiring", "regulation",
    "funding", "trade_show", "ads", "listed_company", "news",
})

_REASON_PRIORITY: dict[str, int] = {
    "expansion": 1,
    "tender": 2,
    "new_product": 3,
    "hiring": 4,
    "regulation": 5,
    "funding": 6,
    "trade_show": 7,
    "product_fit": 8,
    "size": 9,
    "listed_company": 10,
    "ads": 11,
    "news": 12,
    "negative": 13,
}


@dataclass
class NegativeFlagAssessment:
    is_competitor: bool = False
    is_in_house: bool = False
    is_inactive: bool = False
    is_non_b2b: bool = False
    is_reseller_only: bool = False
    incumbent_risk: bool = False
    evidence_ids: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass
class ProductFitAssessment:
    direct_offering_match: float = 0.0   # 0.0 .. 1.0
    segment_alignment: float = 0.0       # 0.0 .. 1.0
    matched_indicators: list[str] = field(default_factory=list)
    evidence_ids: list[str] = field(default_factory=list)
    candidate_reasons: list[dict[str, str | None]] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)
    negative: NegativeFlagAssessment = field(default_factory=NegativeFlagAssessment)


def _parse_size_ratio(lead: ScorerLeadInput, scale_tier: str) -> tuple[float, bool, str]:
    """Return `(ratio_0_to_1, is_known, rationale)`."""
    raw = (lead.company_size or "").strip()
    if raw:
        key = raw.replace(" ", "")
        if key in _SIZE_RANGE_SCORES:
            base = _SIZE_RANGE_SCORES[key]
            ratio = min(1.0, base + 0.25) if scale_tier == "sme" else base
            return round(ratio, 4), True, f"Company size range '{raw}' vs client tier '{scale_tier}'"
        nums = [int(n) for n in re.findall(r"\d+", raw.replace(",", ""))]
        if nums:
            n = max(nums)
            if n >= 500:
                return 1.0, True, f"Large headcount signal ({n}+) fits '{scale_tier}'"
            if n >= 100:
                return 0.8, True, f"Mid-large headcount signal ({n}) fits '{scale_tier}'"
            if n >= 20:
                return (0.85 if scale_tier == "sme" else 0.55), True, f"SME headcount ({n})"
            return (0.7 if scale_tier == "sme" else 0.3), True, f"Small headcount ({n})"

    # Indirect capacity proxies: export countries, product catalogue breadth, certifications.
    signals_found = 0
    details: list[str] = []
    if lead.products:
        signals_found += min(2, max(1, len(lead.products) // 2))
        details.append(f"{len(lead.products)} products")
    if lead.export_countries:
        signals_found += 1
        details.append(f"{len(lead.export_countries)} export markets")
    if lead.certifications:
        signals_found += 1
        details.append(f"{len(lead.certifications)} certifications")
    if signals_found > 0:
        ratio = min(0.85, 0.35 + 0.15 * signals_found)
        return round(ratio, 4), True, f"Inferred capacity from {', '.join(details)}"

    return 0.35, False, "Company size unknown (conservative neutral partial score)"


def _confidence_level(score: float) -> ConfidenceLevel:
    if score >= 0.72:
        return "high"
    if score >= 0.45:
        return "medium"
    return "low"


def _cap_positive_group(contribs: list[FeatureContribution], cap: float) -> float:
    """Scale positive contributions proportionally if their sum exceeds `cap` so sum(points) == dimension_total."""
    raw_sum = sum(c.points for c in contribs)
    if raw_sum <= cap or raw_sum <= 0:
        return round(raw_sum, 4)
    ratio = cap / raw_sum if cap > 0 else 0.0
    running = 0.0
    for idx, c in enumerate(contribs):
        if idx == len(contribs) - 1:
            scaled = round(max(0.0, cap - running), 4)
        else:
            scaled = round(c.points * ratio, 4)
            running += scaled
        c.points = scaled
        c.shap_delta = round(c.points - c.baseline_points, 4)
    return round(sum(c.points for c in contribs), 4)


def _cap_negative_group(contribs: list[FeatureContribution], max_penalty: float) -> float:
    """Scale negative contributions proportionally if their magnitude exceeds `max_penalty`."""
    raw_sum = sum(c.points for c in contribs)  # <= 0
    floor = -abs(max_penalty)
    if raw_sum >= floor or raw_sum >= 0:
        return round(raw_sum, 4)
    ratio = floor / raw_sum if max_penalty > 0 else 0.0
    running = 0.0
    for idx, c in enumerate(contribs):
        if idx == len(contribs) - 1:
            scaled = round(min(0.0, floor - running), 4)
        else:
            scaled = round(c.points * ratio, 4)
            running += scaled
        c.points = scaled
        c.shap_delta = round(c.points - c.baseline_points, 4)
    return round(sum(c.points for c in contribs), 4)


class XAIEngine:
    """Deterministic additive scorer with exact Shapley-baseline deltas and Faithfulness Gate."""

    def __init__(self, weights: WeightProfile | None = None):
        self.weights = weights or WeightProfile()

    def _make_contribution(
        self,
        *,
        feature: str,
        dimension: str,
        raw_value: float,
        weight: float,
        points: float,
        rationale: str,
        baseline_override: float | None = None,
        recency_weight: float | None = None,
        evidence_ids: list[str] | None = None,
    ) -> FeatureContribution:
        pts = round(float(points), 4)
        base = round(
            float(
                baseline_override
                if baseline_override is not None
                else self.weights.baseline_points.get(feature, 0.0)
            ),
            4,
        )
        return FeatureContribution(
            feature=feature,
            dimension=dimension,  # type: ignore[arg-type]
            raw_value=round(float(raw_value), 4),
            weight=round(float(weight), 4),
            points=pts,
            baseline_points=base,
            shap_delta=round(pts - base, 4),
            recency_weight=round(float(recency_weight), 4) if recency_weight is not None else None,
            evidence_ids=list(evidence_ids or []),
            rationale=rationale,
        )

    def verify_reasons(
        self,
        candidate_reasons: list[dict[str, str | None]],
        registry: EvidenceRegistry,
    ) -> tuple[list[ScoreReason], int]:
        """Faithfulness Gate: keep only reasons backed by a verified URL in `registry`, deduped by `evidence_id`."""
        verified: list[ScoreReason] = []
        seen_text_url: set[tuple[str, str]] = set()
        seen_ev_ids: set[str] = set()
        dropped = 0

        for cand in candidate_reasons:
            ev_id = (cand.get("evidence_id") or "").strip() or None
            url = (cand.get("source_url") or "").strip() or None
            date_val = (cand.get("date") or "").strip() or None
            category = (cand.get("category") or "product_fit").strip()
            text = scrub_pii_text(cand.get("text"))

            if ev_id:
                rec = registry.get(ev_id)
                if rec is None:
                    dropped += 1
                    continue
                url = rec.source_url
                if not date_val:
                    date_val = rec.observed_date
                if not text:
                    text = rec.claim

            if not text or not url or not registry.verify_url(url):
                dropped += 1
                continue

            if ev_id and ev_id in seen_ev_ids:
                # Prefer first (e.g. cleaner LLM summary) over duplicate raw claim for the same evidence_id
                continue
            dedup_key = (fold_text(text)[:100], url.lower())
            if dedup_key in seen_text_url:
                continue

            if ev_id:
                seen_ev_ids.add(ev_id)
            seen_text_url.add(dedup_key)

            valid_cat: SignalType = (
                category  # type: ignore[assignment]
                if category in _REASON_PRIORITY
                else "product_fit"
            )
            verified.append(
                ScoreReason(
                    text=text,
                    source_url=url,
                    date=date_val,
                    category=valid_cat,
                    evidence_id=ev_id,
                )
            )

        # Order verified reasons so high-urgency timing & core fit evidence appear first
        verified.sort(key=lambda r: (_REASON_PRIORITY.get(r.category, 99), -(len(r.date or ""))))
        return verified, dropped

    def _geography_ratio(self, lead: ScorerLeadInput, rubric: NeedRubric) -> tuple[float, str]:
        lead_cc = normalize_country_code(lead.country)
        home_cc = normalize_country_code(rubric.home_country)
        target_ccs = {normalize_country_code(c) for c in rubric.target_countries if normalize_country_code(c)}
        if not lead_cc:
            return 0.4, "Lead country unknown"
        if home_cc and lead_cc == home_cc:
            return 1.0, f"Same home country ({lead_cc})"
        if lead_cc in target_ccs:
            return 0.85, f"In client target geography ({lead_cc})"
        if "MENA" in target_ccs and lead_cc in {"EG", "SA", "AE", "KW", "BH", "QA", "OM", "JO"}:
            return 0.85, f"In client MENA target region ({lead_cc})"
        if lead_cc in {"EG", "SA", "AE", "KW", "BH", "QA", "OM", "JO"}:
            return 0.5, f"Adjacent MENA market ({lead_cc})"
        return 0.2, f"Outside primary MENA target markets ({lead_cc})"

    def _build_counterfactuals(
        self,
        *,
        final_score: int,
        breakdown: ScoreBreakdown,
        has_phone: bool,
        has_email: bool,
        has_website: bool,
        size_known: bool,
        has_timing: bool,
        negative: NegativeFlagAssessment,
        lang: OutputLanguage,
    ) -> list[CounterfactualHint]:
        hints: list[CounterfactualHint] = []
        w = self.weights

        if final_score >= w.hot_threshold:
            return hints

        # Disqualified leads (direct competitors or closed businesses) should not get misleading sales upgrade advice.
        if negative.is_competitor or negative.is_inactive:
            flag_label = (
                "منافس مباشر / نشاط متوقف"
                if lang == "ar"
                else ("direct competitor" if negative.is_competitor else "inactive/closed company")
            )
            msg = (
                f"إشارة سلبية حاسمة ({flag_label}، {breakdown.negative:.0f} نقطة) تمنع الترقية ما لم يتضح خلاف ذلك."
                if lang == "ar"
                else f"Disqualifying negative flag ({flag_label}, {breakdown.negative:.0f} pts) caps score unless misclassified."
            )
            target = "warm" if final_score < w.warm_threshold else "hot"
            threshold = w.warm_threshold if target == "warm" else w.hot_threshold
            hints.append(
                CounterfactualHint(
                    target_band=target,  # type: ignore[arg-type]
                    points_needed=round(float(threshold - final_score), 1),
                    actionable_changes=[msg],
                )
            )
            return hints

        timing_headroom = round(max(0.0, w.timing_max - breakdown.timing), 1)
        size_headroom = round(max(0.0, w.size_max - breakdown.size), 1)
        pf_headroom = round(max(0.0, w.product_fit_max - breakdown.product_fit), 1)

        targets: list[tuple[str, int]] = []
        if final_score < w.warm_threshold:
            targets.append(("warm", w.warm_threshold))
        if final_score < w.hot_threshold:
            targets.append(("hot", w.hot_threshold))

        for band, threshold in targets:
            needed = round(float(threshold - final_score), 1)
            actions: list[str] = []
            if not has_timing and timing_headroom >= 5.0:
                max_gain = min(timing_headroom, max(w.timing_weights.values(), default=16.0))
                actions.append(
                    f"إشارة توقيت حديثة (توسع / مناقصة / توظيف) (حتى +{max_gain:.0f} نقطة)"
                    if lang == "ar"
                    else f"Verified recent timing signal (expansion/tender/hiring) (up to +{max_gain:.0f} pts)"
                )
            elif timing_headroom >= 5.0:
                actions.append(
                    f"إشارة توقيت إضافية حديثة (متاح حتى +{timing_headroom:.0f} نقطة)"
                    if lang == "ar"
                    else f"Additional recent timing signal (up to +{timing_headroom:.0f} pts headroom)"
                )
            if not has_email and w.email_weight >= 1.0:
                actions.append(
                    f"بريد إلكتروني رسمي للشركة (+{w.email_weight:.0f} نقاط)"
                    if lang == "ar"
                    else f"Verified company email (+{w.email_weight:.0f} pts)"
                )
            if not has_phone and w.phone_weight >= 1.0:
                actions.append(
                    f"هاتف رسمي للشركة (+{w.phone_weight:.0f} نقاط)"
                    if lang == "ar"
                    else f"Verified company phone (+{w.phone_weight:.0f} pts)"
                )
            if not has_website and w.website_weight >= 1.0:
                actions.append(
                    f"موقع إلكتروني رسمي (+{w.website_weight:.0f} نقاط)"
                    if lang == "ar"
                    else f"Verified official website (+{w.website_weight:.0f} pts)"
                )
            if not size_known and size_headroom >= 3.0:
                actions.append(
                    f"تأكيد حجم الشركة أو الطاقة الإنتاجية (حتى +{size_headroom:.0f} نقاط)"
                    if lang == "ar"
                    else f"Confirm company headcount/capacity (up to +{size_headroom:.0f} pts)"
                )
            if pf_headroom >= 6.0:
                actions.append(
                    f"قائمة منتجات موثقة تثبت الاحتياج المباشر (حتى +{pf_headroom:.0f} نقطة)"
                    if lang == "ar"
                    else f"Verified product list proving direct usage of client offerings (up to +{pf_headroom:.0f} pts)"
                )
            if breakdown.negative < 0:
                actions.append(
                    f"التحقق من المخاطر السلبية الحالية ({breakdown.negative:.0f} نقطة)"
                    if lang == "ar"
                    else f"Verify/clear negative risk flag ({breakdown.negative:.0f} pts)"
                )
            if not actions:
                actions.append(
                    "إضافة مصادر مستقلة موثقة لرفع درجة الثقة"
                    if lang == "ar"
                    else "Add independent verified sources to raise confidence score"
                )
            hints.append(
                CounterfactualHint(
                    target_band=band,  # type: ignore[arg-type]
                    points_needed=needed,
                    actionable_changes=actions[:4],
                )
            )
        return hints

    def evaluate(
        self,
        *,
        lead: ScorerLeadInput,
        rubric: NeedRubric,
        registry: EvidenceRegistry,
        fit: ProductFitAssessment,
        has_valid_phone: bool,
        has_valid_email: bool,
        has_valid_website: bool,
    ) -> tuple[ScoreBreakdown, XAIExplanation, list[ScoreReason]]:
        w = self.weights
        contributions: list[FeatureContribution] = []
        missing_evidence: list[str] = []

        # 1. Product Fit (0 .. product_fit_max)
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
                    f"Matched indicators: {', '.join(fit.matched_indicators[:5])}"
                    if fit.matched_indicators
                    else "Weak or no direct offering match in lead description/products"
                ),
            ),
            self._make_contribution(
                feature="product_fit.segment_alignment",
                dimension="product_fit",
                raw_value=seg_ratio,
                weight=w.segment_alignment_weight,
                points=seg_ratio * w.segment_alignment_weight,
                evidence_ids=fit.evidence_ids,
                rationale=f"Industry '{lead.industry or 'unknown'}' alignment with target buyer segments",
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

        # 2. Timing Signals (0 .. timing_max) — atomic per-signal contributions with recency decay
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
                    rationale="No verified timing signals observed yet",
                )
            )
            missing_evidence.append(
                "لا توجد إشارات توقيت حديثة (توسع / توظيف / مناقصة)"
                if rubric.output_language == "ar"
                else "No verified timing signals (expansion, hiring, tender, or launch)"
            )
        else:
            # Group records by signal_type with diminishing returns (1.0, 0.5, 0.25) within each type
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

        # 3. Size / Capacity (0 .. size_max)
        size_ratio, size_known, size_rationale = _parse_size_ratio(lead, rubric.scale_tier)
        size_group = [
            self._make_contribution(
                feature="size.capacity_fit",
                dimension="size",
                raw_value=size_ratio,
                weight=w.size_max,
                points=size_ratio * w.size_max,
                rationale=size_rationale,
            )
        ]
        size_total = _cap_positive_group(size_group, w.size_max)
        contributions.extend(size_group)
        if not size_known:
            missing_evidence.append(
                "حجم الشركة/الطاقة الإنتاجية غير معروف"
                if rubric.output_language == "ar"
                else "Company headcount / production capacity not confirmed"
            )

        # 4. Reachability (0 .. reachability_max) — company channels only
        reach_group = [
            self._make_contribution(
                feature="reachability.phone",
                dimension="reachability",
                raw_value=1.0 if has_valid_phone else 0.0,
                weight=w.phone_weight,
                points=w.phone_weight if has_valid_phone else 0.0,
                rationale="Verified company phone present" if has_valid_phone else "Company phone missing or invalid",
            ),
            self._make_contribution(
                feature="reachability.email",
                dimension="reachability",
                raw_value=1.0 if has_valid_email else 0.0,
                weight=w.email_weight,
                points=w.email_weight if has_valid_email else 0.0,
                rationale="Verified non-freemail company email present" if has_valid_email else "Company email missing or personal/freemail filtered",
            ),
            self._make_contribution(
                feature="reachability.website",
                dimension="reachability",
                raw_value=1.0 if has_valid_website else 0.0,
                weight=w.website_weight,
                points=w.website_weight if has_valid_website else 0.0,
                rationale="Official website present" if has_valid_website else "Website missing",
            ),
        ]
        reachability_total = _cap_positive_group(reach_group, w.reachability_max)
        contributions.extend(reach_group)
        if not has_valid_email:
            missing_evidence.append(
                "البريد الإلكتروني الرسمي للشركة غير متاح"
                if rubric.output_language == "ar"
                else "Verified company email missing"
            )

        # 5. Confidence (0 .. confidence_max) — independent domains + identity + completeness
        distinct_domains = len(registry.distinct_domains())
        domain_ratio = min(1.0, distinct_domains / 3.0)
        completeness_parts = sum(
            1 for flag in (
                bool(lead.description),
                bool(lead.products),
                bool(lead.industry),
                bool(lead.address or lead.city),
            )
            if flag
        )
        comp_ratio = completeness_parts / 4.0
        if lead.identity_confidence is not None:
            comp_ratio = round(0.5 * comp_ratio + 0.5 * lead.identity_confidence, 4)

        conf_group = [
            self._make_contribution(
                feature="confidence.source_diversity",
                dimension="confidence",
                raw_value=domain_ratio,
                weight=w.source_diversity_weight,
                points=domain_ratio * w.source_diversity_weight,
                rationale=f"{distinct_domains} independent verified source domain(s)",
            ),
            self._make_contribution(
                feature="confidence.completeness",
                dimension="confidence",
                raw_value=comp_ratio,
                weight=w.completeness_weight,
                points=comp_ratio * w.completeness_weight,
                rationale=f"Completeness: {completeness_parts}/4 key fields"
                + (f", identity_confidence={lead.identity_confidence:.2f}" if lead.identity_confidence is not None else ""),
            ),
        ]
        confidence_total = _cap_positive_group(conf_group, w.confidence_max)
        contributions.extend(conf_group)

        # 6. Negative Signals (-negative_max_penalty .. 0) — atomic per-flag contributions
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

        neg_total = _cap_negative_group(neg_group, w.negative_max_penalty)
        contributions.extend(neg_group)

        # Exact additive total + dual Glass-Box XAI invariants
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
        dim_sum = (
            product_fit_total
            + timing_total
            + size_total
            + reachability_total
            + confidence_total
            + neg_total
        )

        assert math.isclose(raw_score, dim_sum, abs_tol=1e-2), (
            f"Dimension cap additivity violated: raw_score={raw_score} vs dim_sum={dim_sum}"
        )
        assert math.isclose(
            sum(c.shap_delta for c in contributions),
            raw_score - base_score,
            abs_tol=1e-2,
        ), "Shapley baseline additivity invariant violated"

        final_score = int(round(max(0.0, min(100.0, raw_score))))
        confidence_score = (
            round(max(0.0, min(1.0, confidence_total / w.confidence_max)), 3)
            if w.confidence_max > 0
            else 0.0
        )

        # Faithfulness Gate on all candidate reasons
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

        counterfactuals = self._build_counterfactuals(
            final_score=final_score,
            breakdown=breakdown,
            has_phone=has_valid_phone,
            has_email=has_valid_email,
            has_website=has_valid_website,
            size_known=size_known,
            has_timing=bool(timing_records),
            negative=neg,
            lang=rubric.output_language,
        )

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
        return breakdown, xai, verified_reasons

    def attach_contrastive_notes(self, ranked_leads: list[ScoredLead], lang: OutputLanguage = "en") -> None:
        """Populate `xai.contrastive_note` explaining why each lead outranks the lead below it."""
        total = len(ranked_leads)
        for idx, lead in enumerate(ranked_leads):
            if idx + 1 >= total:
                lead.xai.contrastive_note = (
                    f"الترتيب #{lead.rank} من {total} (أدنى درجة في القائمة الحالية)"
                    if lang == "ar"
                    else f"Ranked #{lead.rank} of {total} (lowest score in current batch)."
                )
                continue
            below = ranked_leads[idx + 1]
            diff = lead.need_score - below.need_score
            dim_deltas = {
                "product_fit": lead.breakdown.product_fit - below.breakdown.product_fit,
                "timing": lead.breakdown.timing - below.breakdown.timing,
                "size": lead.breakdown.size - below.breakdown.size,
                "reachability": lead.breakdown.reachability - below.breakdown.reachability,
                "confidence": lead.breakdown.confidence - below.breakdown.confidence,
                "negative": lead.breakdown.negative - below.breakdown.negative,
            }
            top_dim, top_delta = max(dim_deltas.items(), key=lambda kv: abs(kv[1]))
            if lang == "ar":
                lead.xai.contrastive_note = (
                    f"الترتيب #{lead.rank} (+{diff} نقطة عن #{below.rank} '{below.company_name}')، "
                    f"وأكبر فرق في '{top_dim}' ({top_delta:+.1f} نقطة)."
                )
            else:
                lead.xai.contrastive_note = (
                    f"Ranked #{lead.rank} (+{diff} pts vs #{below.rank} '{below.company_name}'); "
                    f"largest edge in {top_dim} ({top_delta:+.1f} pts)."
                )


def score_confidence_label(confidence_score: float) -> ConfidenceLevel:
    return _confidence_level(confidence_score)
