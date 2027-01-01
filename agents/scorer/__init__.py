"""Agent 5 (Need Scorer) — Glass-Box Explainable AI lead scoring for Jusoor (PostgreSQL-first)."""

from agents.scorer.agent import NeedScorerAgent
from agents.scorer.eval import (
    EvidenceAuditItem,
    RankingEvalReport,
    compute_evidence_precision,
    evaluate_ranking,
    sample_evidence_audit,
    summarize_efficiency,
)
from agents.scorer.evidence import (
    EvidenceRegistry,
    UrlCheckResult,
    is_placeholder_url,
    recency_decay,
    sanitize_contact,
    validate_urls_async,
)
from agents.scorer.feedback import FeedbackStore, PostgresFeedbackStore, WeightCalibrator
from agents.scorer.live_search import LiveSignalSearcher
from agents.scorer.report import render_html_report, render_markdown_report
from agents.scorer.rubric import RubricBuilder
from agents.scorer.schemas import (
    CalibrationReport,
    ContactInfo,
    CounterfactualHint,
    CreditSummary,
    EvidenceRecord,
    FeatureContribution,
    GoldenCreditPolicy,
    LeadOutcome,
    NeedRubric,
    PromotionXAI,
    RunTelemetry,
    ScoreBreakdown,
    ScoreReason,
    ScoredLead,
    ScorerLeadInput,
    ScorerResponse,
    ScorerRunMeta,
    SignalLiftItem,
    SkippedLead,
    XAIExplanation,
)
from agents.scorer.signals import InMemorySignalProvider, PostgresSignalProvider, SignalProvider
from agents.scorer.silver import estimate_company_scale, qualifies_silver_plus
from agents.scorer.silver_xai import SilverXAIEngine, attach_promotion_xai
from agents.scorer.weights import WeightProfile, silver_weight_profile
from agents.scorer.xai_engine import XAIEngine

__all__ = [
    "CalibrationReport",
    "ContactInfo",
    "CounterfactualHint",
    "CreditSummary",
    "EvidenceAuditItem",
    "EvidenceRecord",
    "EvidenceRegistry",
    "FeatureContribution",
    "FeedbackStore",
    "GoldenCreditPolicy",
    "InMemorySignalProvider",
    "LeadOutcome",
    "LiveSignalSearcher",
    "NeedRubric",
    "NeedScorerAgent",
    "PostgresFeedbackStore",
    "PostgresSignalProvider",
    "PromotionXAI",
    "RankingEvalReport",
    "RubricBuilder",
    "RunTelemetry",
    "ScoreBreakdown",
    "ScoreReason",
    "ScoredLead",
    "ScorerLeadInput",
    "ScorerResponse",
    "ScorerRunMeta",
    "SignalLiftItem",
    "SignalProvider",
    "SilverXAIEngine",
    "SkippedLead",
    "UrlCheckResult",
    "WeightCalibrator",
    "WeightProfile",
    "XAIExplanation",
    "XAIEngine",
    "attach_promotion_xai",
    "compute_evidence_precision",
    "estimate_company_scale",
    "evaluate_ranking",
    "is_placeholder_url",
    "qualifies_silver_plus",
    "recency_decay",
    "render_html_report",
    "render_markdown_report",
    "sample_evidence_audit",
    "sanitize_contact",
    "silver_weight_profile",
    "summarize_efficiency",
    "validate_urls_async",
]
