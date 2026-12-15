from typing import Literal

from pydantic import BaseModel, Field, ConfigDict


BusinessModel = Literal[
    "manufacturer",
    "distributor",
    "service_provider",
    "software",
    "contractor",
    "trader",
    "other",
]


class Evidence(BaseModel):
    source_url: str
    snippet: str


class Offering(BaseModel):
    name: str
    kind: Literal["product", "service"]
    description: str
    category: str
    evidence: list[Evidence] = Field(default_factory=list)


# Internal extraction schema.
# It allows the LLM to return null for fields it cannot identify.
class CompanyProfileDraft(BaseModel):
    model_config = ConfigDict(extra="ignore")

    company_name: str | None = None
    country: str | None = None
    languages: list[str] = Field(default_factory=list)

    primary_domain: str | None = None
    secondary_domains: list[str] = Field(default_factory=list)

    business_model: BusinessModel | None = None

    offerings: list[Offering] = Field(default_factory=list)

    stated_customers: list[str] = Field(default_factory=list)
    target_buyer_segments: list[str] = Field(default_factory=list)

    geography_served: list[str] = Field(default_factory=list)
    size_signals: list[str] = Field(default_factory=list)

    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    gaps: list[str] = Field(default_factory=list)



# Final output schema
class CompanyProfile(BaseModel):
    company_name: str
    country: str | None = None
    languages: list[str] = Field(default_factory=list)

    primary_domain: str
    secondary_domains: list[str] = Field(default_factory=list)

    business_model: BusinessModel

    offerings: list[Offering] = Field(default_factory=list)

    stated_customers: list[str] = Field(default_factory=list)
    target_buyer_segments: list[str] = Field(default_factory=list)

    geography_served: list[str] = Field(default_factory=list)
    size_signals: list[str] = Field(default_factory=list)

    confidence: float = Field(ge=0.0, le=1.0)
    gaps: list[str] = Field(default_factory=list)