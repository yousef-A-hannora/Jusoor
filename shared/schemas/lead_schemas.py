from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from shared.schemas.output_schemas import CompanyProfile
from shared.input_guardrails import clean_text_tree

LeadTier = Literal["golden", "bronze", "silver"]
TicketStatus = Literal["pending", "final"]


class DecisionMaker(BaseModel):
    """A person who can decide on a purchase, as published by the company (agents/collector/agents/RULES.md rule 1)."""

    full_name: str
    job_title: str
    role_group: Literal["owner", "executive", "procurement", "management"]
    email: str | None = None
    phone: str | None = None
    profile_url: str | None = None
    source_url: str


class LeadRecord(BaseModel):
    """A candidate business stored in the 3-tier lead database."""

    id: str
    tier: LeadTier
    company_name: str
    category: str
    subcategories: list[str] = Field(default_factory=list)
    country: str
    location: str
    description: str | None = None
    email: str | None = None
    phone: str | None = None
    website: str | None = None
    domain: str | None = None
    address: str | None = None
    company_size: str | None = None
    buying_signals: list[str] = Field(default_factory=list)
    source_urls: list[str] = Field(default_factory=list)
    missing_fields: list[str] = Field(default_factory=list)


class MatchedLead(BaseModel):
    """A selected company with its info (missing fields as null), explanation, and Agent 3 handoff fields."""

    id: str
    company_name: str
    tier: LeadTier
    category: str
    subcategories: list[str] = Field(default_factory=list)
    country: str
    location: str
    description: str | None = None
    email: str | None = None
    phone: str | None = None
    website: str | None = None
    domain: str | None = None
    address: str | None = None
    company_size: str | None = None
    buying_signals: list[str] = Field(default_factory=list)
    source_urls: list[str] = Field(default_factory=list)
    buying_signals_matched: list[str] = Field(default_factory=list)
    explanation: str
    fit_score: float = Field(default=0.0, ge=0.0, le=1.0)
    decision_makers: list[DecisionMaker] = Field(default_factory=list)
    fields_for_agent3: list[str] = Field(default_factory=list)


class LeadMatchRequest(BaseModel):
    """Request payload for Agent 2 lead matching."""

    model_config = ConfigDict(extra="forbid")

    company_profile: CompanyProfile
    total_leads: int = Field(default=1000, ge=1, le=1000)
    use_llm: bool = True

    @model_validator(mode="before")
    @classmethod
    def sanitize_profile_tree(cls, value):
        if isinstance(value, dict):
            return clean_text_tree(value, max_string=4000, max_items=100, max_nodes=1500)
        return value

    @field_validator("company_profile")
    @classmethod
    def validate_required_profile_strings(cls, profile: CompanyProfile) -> CompanyProfile:
        if not profile.company_name.strip() or not profile.primary_domain.strip():
            raise ValueError("company_name and primary_domain must be non-empty.")
        return profile


class EnricherCompletion(BaseModel):
    """Completion signal returned by the Enricher after processing Silver leads."""

    ticket_id: str
    promoted_ids: list[str] = Field(default_factory=list)
    failed_ids: list[str] = Field(default_factory=list)
    timed_out: bool = False


class LeadMatchResponse(BaseModel):
    """Response payload of matched companies passed downstream to Scorer."""

    company_name: str
    ticket_id: str | None = None
    ticket_status: TicketStatus = "final"
    shortfall: int = 0
    total_requested: int
    total_returned: int
    tier_breakdown: dict[str, int]
    leads: list[MatchedLead] = Field(default_factory=list)
