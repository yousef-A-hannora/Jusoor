from typing import Any, Literal

from pydantic import BaseModel, Field

EnrichmentStatus = Literal["enriched", "partial", "not_found", "ambiguous"]
DataLevel = Literal["gold", "silver", "bronze"]
EvalMode = Literal["silver", "bronze-website", "bronze-hard"]

ENRICHABLE_FIELDS: tuple[str, ...] = (
    "website",
    "domain",
    "phone",
    "email",
    "industry",
    "description",
    "city",
    "address",
)


class FieldEvidence(BaseModel):
    """A single proven company field value with provenance."""

    value: str
    source_url: str
    snippet: str = ""
    confidence: float = Field(default=0.7, ge=0.0, le=1.0)
    method: str = "structured"  # structured | llm | social | search


class FieldConflict(BaseModel):
    """A candidate value that disagrees with an already stored field."""

    field: str
    existing_value: str
    candidate_value: str
    source_url: str
    snippet: str = ""


class EnrichmentJob(BaseModel):
    """Input unit for enriching a single company record."""

    company_id: int
    company_key: str = ""
    company_name: str
    country: str
    city: str | None = None
    known: dict[str, Any] = Field(default_factory=dict)
    missing_fields: list[str] = Field(default_factory=list)
    source_urls: list[str] = Field(default_factory=list)
    tier: DataLevel = "bronze"
    dry_run: bool = False


class EnrichmentResult(BaseModel):
    """Structured output returned by the enricher pipeline for one company."""

    company_id: int
    company_key: str = ""
    status: EnrichmentStatus = "not_found"
    identity_confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    identity_evidence: list[str] = Field(default_factory=list)
    filled: dict[str, FieldEvidence] = Field(default_factory=dict)
    conflicts: list[FieldConflict] = Field(default_factory=list)
    still_missing: list[str] = Field(default_factory=list)
    pages_read: list[str] = Field(default_factory=list)
    queries_used: list[str] = Field(default_factory=list)
    seconds: float = 0.0
    previous_level: DataLevel = "bronze"
    new_level: DataLevel = "bronze"
    notes: list[str] = Field(default_factory=list)
    llm_usage: dict[str, int] = Field(default_factory=dict)
    action_trace: list[dict[str, Any]] = Field(default_factory=list)
    verification: dict[str, Any] = Field(default_factory=dict)
    evidence_store: list[dict[str, Any]] = Field(default_factory=list)
    url_records: list[dict[str, Any]] = Field(default_factory=list)
    provider_calls: list[dict[str, Any]] = Field(default_factory=list)
    execution_status: str = "unknown"
    stop_reason: str = "unknown"
    outcome: str = "unknown"
    qualification: dict[str, Any] = Field(default_factory=dict)
    industry_prediction: dict[str, Any] = Field(default_factory=dict)
    description_claims: list[dict[str, Any]] = Field(default_factory=list)
    domain_lifecycle: list[dict[str, Any]] = Field(default_factory=list)
    source_records: list[dict[str, Any]] = Field(default_factory=list)
    stop_detail: dict[str, Any] = Field(default_factory=dict)


class EvalItemScore(BaseModel):
    """Evaluation comparison between recovered values and hidden Gold truth."""

    company_id: int
    company_name: str
    mode: EvalMode
    status: EnrichmentStatus
    identity_confidence: float
    masked_fields: list[str] = Field(default_factory=list)
    field_scores: dict[str, dict[str, Any]] = Field(default_factory=dict)
    recovered_count: int = 0
    matched_count: int = 0
    promoted: bool = False
    seconds: float = 0.0
    queries_count: int = 0
    notes: list[str] = Field(default_factory=list)


class EvalReport(BaseModel):
    """Aggregate report for a Gold hold-out evaluation run."""

    mode: EvalMode
    snapshot_path: str
    total_companies: int
    status_counts: dict[str, int] = Field(default_factory=dict)
    fill_rate: float = 0.0
    exact_match_rate: float = 0.0
    promotion_rate: float = 0.0
    median_seconds: float = 0.0
    per_field: dict[str, dict[str, Any]] = Field(default_factory=dict)
    items: list[EvalItemScore] = Field(default_factory=list)
