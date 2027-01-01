from typing import Annotated, Literal, get_args

from pydantic import BaseModel, Field, ConfigDict, StringConstraints, model_validator
from shared.input_guardrails import clean_text_tree


BusinessModel = Literal[
    "manufacturer",
    "distributor",
    "service_provider",
    "software",
    "contractor",
    "trader",
    "other",
]
ShortText = Annotated[str, StringConstraints(max_length=200)]
LongText = Annotated[str, StringConstraints(max_length=2000)]
DomainText = Annotated[str, StringConstraints(max_length=253)]


def _limit(metadata):
    return next((m.max_length for m in metadata if getattr(m, "max_length", None) is not None), None)


class _Fitted(BaseModel):
    """What an LLM wrote: too long texts and lists are cut and unknown keys ignored. Refusing them would fail the
    client's whole search, because an LLM keeps no exact length."""
    model_config = ConfigDict(extra="ignore")

    @model_validator(mode="before")
    @classmethod
    def fit(cls, value):
        if not isinstance(value, dict):
            return value
        out = dict(value)
        for name, field in cls.model_fields.items():
            given, limit = out.get(name), _limit(field.metadata)
            if isinstance(given, str) and limit:
                out[name] = given[:limit]
            elif isinstance(given, list):
                items = [m for arg in get_args(field.annotation) for m in getattr(arg, "__metadata__", ())]
                each = _limit(items)
                out[name] = [g[:each] if each and isinstance(g, str) else g for g in given[:limit]]
        return out


class Evidence(_Fitted):
    source_url: str = Field(max_length=2000)
    snippet: LongText = Field(max_length=2000)


class Offering(_Fitted):
    name: str = Field(max_length=200)
    kind: Literal["product", "service"]
    description: LongText = Field(max_length=2000)
    category: str = Field(max_length=120)
    evidence: list[Evidence] = Field(default_factory=list, max_length=20)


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
class CompanyProfile(_Fitted):
    company_name: str = Field(max_length=200)
    country: str | None = Field(default=None, max_length=100)
    languages: list[Annotated[str, StringConstraints(max_length=64)]] = Field(default_factory=list, max_length=20)

    primary_domain: str = Field(max_length=253)
    secondary_domains: list[DomainText] = Field(default_factory=list, max_length=40)

    business_model: BusinessModel

    offerings: list[Offering] = Field(default_factory=list, max_length=40)

    stated_customers: list[ShortText] = Field(default_factory=list, max_length=60)
    target_buyer_segments: list[ShortText] = Field(default_factory=list, max_length=60)

    geography_served: list[ShortText] = Field(default_factory=list, max_length=60)
    size_signals: list[ShortText] = Field(default_factory=list, max_length=40)

    confidence: float = Field(ge=0.0, le=1.0)
    gaps: list[Annotated[str, StringConstraints(max_length=500)]] = Field(default_factory=list, max_length=40)

    @model_validator(mode="before")
    @classmethod
    def sanitize_user_profile(cls, value):
        if isinstance(value, dict):
            return clean_text_tree(value, max_string=4000, max_items=100, max_nodes=6000)
        return value
