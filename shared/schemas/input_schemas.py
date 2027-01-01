from typing import Literal
from uuid import uuid4

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator
from shared.input_guardrails import clean_text
from shared.url_safety import UnsafeURL, validate_url
from shared.schemas.output_schemas import CompanyProfile, CompanyProfileDraft


class CompanyInput(BaseModel):
    """
    Information supplied by the user before profiling.
    A website is optional if a company description is provided.
    """

    model_config = ConfigDict(extra="forbid")

    website_url: str | None = Field(default=None, max_length=500)

    company_description: str | None = Field(default=None, max_length=4000)

    business_domain: str | None = Field(default=None, max_length=200)

    products_services: list[Annotated[str, StringConstraints(max_length=200)]] = Field(default_factory=list, max_length=40)

    excluded_domains: list[Annotated[str, StringConstraints(max_length=253)]] = Field(default_factory=list, max_length=40)

    excluded_competitors: list[Annotated[str, StringConstraints(max_length=200)]] = Field(default_factory=list, max_length=40)

    @field_validator("website_url", "company_description", "business_domain", mode="before")
    @classmethod
    def sanitize_scalar_text(cls, value, info):
        limits = {"website_url": 500, "company_description": 4000, "business_domain": 200}
        return (clean_text(value, max_length=limits[info.field_name], lines=info.field_name == "company_description")
                if value is not None else None)

    @field_validator("products_services", "excluded_domains", "excluded_competitors", mode="before")
    @classmethod
    def sanitize_text_items(cls, value, info):
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError("Expected a list of text values.")
        if len(value) > 40:
            raise ValueError("Lists may contain at most 40 items.")
        item_limit = {"products_services": 200, "excluded_domains": 253, "excluded_competitors": 200}[info.field_name]
        return [clean_text(item, max_length=item_limit) for item in value]

    @field_validator("website_url")
    @classmethod
    def validate_website_url(cls, value):
        if value is None or not value:
            return None
        if not value.startswith(("http://", "https://")):
            value = "https://" + value
        try:
            return validate_url(value, resolve=False)[0]
        except UnsafeURL as exc:
            raise ValueError("Website URL must use HTTP or HTTPS, a standard port, and a public host without credentials.") from exc

    @model_validator(mode="after")
    def validate_input(self):
        has_website = bool(self.website_url and self.website_url.strip())

        has_description = bool(
            self.company_description and self.company_description.strip()
        )

        has_domain = bool(
            self.business_domain and self.business_domain.strip()
        )

        if not any([has_website, has_description, has_domain]):
            raise ValueError(
                "Provide a company website, description, or business domain."
            )

        return self


class SourceDocument(BaseModel):
    """
    A crawled page or a user-provided source of information.
    """

    url: str
    title: str
    text: str


class ProfileQuestion(BaseModel):
    field: str
    question: str


class ProfilerSession(BaseModel):
    """
    State retained between the initial profiling request
    and subsequent user clarifications.
    """

    session_id: str = Field(default_factory=lambda: uuid4().hex)

    company_input: CompanyInput

    sources: list[SourceDocument] = Field(default_factory=list)

    draft: CompanyProfileDraft

    answers: dict[str, str] = Field(default_factory=dict)

    scrape_warnings: list[str] = Field(default_factory=list)


class ProfileRunResult(BaseModel):
    status: Literal["needs_input", "completed"]

    profile: CompanyProfile | None = None

    questions: list[ProfileQuestion] = Field(default_factory=list)

    session: ProfilerSession | None = None

    warnings: list[str] = Field(default_factory=list)
