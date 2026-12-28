from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field, model_validator
from shared.schemas.output_schemas import CompanyProfile, CompanyProfileDraft


class CompanyInput(BaseModel):
    """
    Information supplied by the user before profiling.
    A website is optional if a company description is provided.
    """

    website_url: str | None = None

    company_description: str | None = None

    business_domain: str | None = None

    products_services: list[str] = Field(default_factory=list)

    excluded_domains: list[str] = Field(default_factory=list)

    excluded_competitors: list[str] = Field(default_factory=list)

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