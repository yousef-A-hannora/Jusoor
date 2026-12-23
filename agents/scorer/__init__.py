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
    LeadScoreRequest,
    NeedRubric,
    RunTelemetry,
    ScoreBreakdown,
    ScoreReason,
    ScoredLead,
    ScorerLeadInput,
    ScorerResponse,
    ScorerRunMeta,
    SkippedLead,
    XAIExplanation,
)
from agents.scorer.signals import InMemorySignalProvider, PostgresSignalProvider, SignalProvider
from agents.scorer.weights import WeightProfile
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
    "LeadScoreRequest",
    "LiveSignalSearcher",
    "NeedRubric",
    "NeedScorerAgent",
    "PostgresFeedbackStore",
    "PostgresSignalProvider",
    "RankingEvalReport",
    "RubricBuilder",
    "RunTelemetry",
    "ScoreBreakdown",
    "ScoreReason",
    "ScoredLead",
    "ScorerLeadInput",
    "ScorerResponse",
    "ScorerRunMeta",
    "SignalProvider",
    "SkippedLead",
    "UrlCheckResult",
    "WeightCalibrator",
    "WeightProfile",
    "XAIExplanation",
    "XAIEngine",
    "compute_evidence_precision",
    "evaluate_ranking",
    "is_placeholder_url",
    "recency_decay",
    "render_html_report",
    "render_markdown_report",
    "sample_evidence_audit",
    "sanitize_contact",
    "summarize_efficiency",
    "validate_urls_async",
]
