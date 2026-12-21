from shared.schemas.input_schemas import (
    CompanyInput,
    CompanyProfile,
    CompanyProfileDraft,
    ProfilerSession,
    ProfileQuestion,
    ProfileRunResult,
    SourceDocument,
)
from .scraper import ScraplingWebsiteScraper
from .extractor import ProfileExtractor


class CompanyProfilerAgent:
    def __init__(
        self,
        scraper: ScraplingWebsiteScraper,
        extractor: ProfileExtractor,
    ):

        self.scraper = scraper
        self.extractor = extractor

    # 1. Convert user input to a source document
    @staticmethod
    def build_user_source(
        company_input: CompanyInput,
    ) -> SourceDocument | None:

        information = []

        if company_input.company_description:
            information.append(
                "Company description:\n" + company_input.company_description
            )

        if company_input.business_domain:
            information.append("Business domain:\n" + company_input.business_domain)

        if company_input.products_services:
            information.append(
                "Products and services:\n"
                + "\n".join(f"- {item}" for item in company_input.products_services)
            )

        if not information:
            return None

        return SourceDocument(
            url="user_input://initial-company-brief",
            title="User-provided company information",
            text="\n\n".join(information),
        )

    # 2. Initial profiling
    async def start(
        self,
        company_input: CompanyInput,
    ) -> ProfileRunResult:

        sources: list[SourceDocument] = []

        warnings: list[str] = []

        # First: scrape the website when supplied.
        if company_input.website_url:
            try:
                website_sources, scrape_warnings = await self.scraper.scrape(
                    company_input.website_url
                )

                sources.extend(website_sources)

                warnings.extend(scrape_warnings)

            except Exception as exc:
                warnings.append(f"Website scraping failed: {str(exc)}")

        # Second: add the user's own company information.
        user_source = self.build_user_source(company_input)

        if user_source:
            sources.append(user_source)

        # Third: extract a preliminary company profile.
        draft = await self.extractor.extract(
            company_input=company_input,
            sources=sources,
        )

        # Retain everything needed for clarification.
        session = ProfilerSession(
            company_input=company_input,
            sources=sources,
            draft=draft,
            scrape_warnings=warnings,
        )

        return self._build_result(session)

    # 3. Missing information detection
    @staticmethod
    def get_missing_fields(
        draft: CompanyProfileDraft,
    ) -> list[ProfileQuestion]:

        questions = []

        if not draft.company_name:
            questions.append(
                ProfileQuestion(
                    field="company_name",
                    question=("What is the official name of your company?"),
                )
            )

        if not draft.primary_domain:
            questions.append(
                ProfileQuestion(
                    field="primary_domain",
                    question=(
                        "What is your company's main industry "
                        "or business domain? Please provide "
                        "a short description."
                    ),
                )
            )

        if not draft.business_model:
            questions.append(
                ProfileQuestion(
                    field="business_model",
                    question=(
                        "Which business model best describes "
                        "your company: manufacturer, distributor, "
                        "service_provider, software, contractor, "
                        "trader, or other?"
                    ),
                )
            )

        if not draft.offerings:
            questions.append(
                ProfileQuestion(
                    field="offerings",
                    question=(
                        "What are your main products and/or "
                        "services? Please provide their names "
                        "and short descriptions."
                    ),
                )
            )

        if not draft.geography_served:
            questions.append(
                ProfileQuestion(
                    field="geography_served",
                    question=(
                        "Which countries or geographical regions "
                        "does your company sell products to or "
                        "provide services in?"
                    ),
                )
            )

        return questions

    # 4. Resume after user clarification
    async def resume(
        self,
        session: ProfilerSession,
        answers: dict[str, str],
    ) -> ProfileRunResult:

        if not answers:
            return self._build_result(session)

        # Normalize the user answers.
        normalized_answers = {
            str(key): str(value).strip()
            for key, value in answers.items()
            if value is not None and str(value).strip()
        }

        if not normalized_answers:
            return self._build_result(session)

        session.answers.update(normalized_answers)

        # Preserve the user's clarifications as evidence.
        clarification_number = len(session.answers)

        clarification_source = SourceDocument(
            url=(f"user_input://clarifications/{clarification_number}"),
            title="User-provided clarifications",
            text="\n".join(
                f"{field}: {answer}" for field, answer in normalized_answers.items()
            ),
        )

        session.sources.append(clarification_source)

        # Re-extract using all previous information,
        # the previous draft, and the new clarifications.
        updated_draft = await self.extractor.extract(
            company_input=session.company_input,
            sources=session.sources,
            previous_draft=session.draft,
            clarifications=session.answers,
        )

        session.draft = updated_draft

        return self._build_result(session)

    # 5. Convert draft into final schema
    @staticmethod
    def finalize_profile(
        draft: CompanyProfileDraft,
    ) -> CompanyProfile:

        # This should only be called after missing fields
        # have been resolved.
        if not draft.company_name:
            raise ValueError("Company name is missing.")

        if not draft.primary_domain:
            raise ValueError("Primary domain is missing.")

        if not draft.business_model:
            raise ValueError("Business model is missing.")

        if not draft.offerings:
            raise ValueError("Company offerings are missing.")

        if not draft.geography_served:
            raise ValueError("Geography served is missing.")

        return CompanyProfile(
            company_name=draft.company_name.strip(),
            country=draft.country,
            languages=draft.languages,
            primary_domain=draft.primary_domain.strip(),
            secondary_domains=draft.secondary_domains,
            business_model=draft.business_model,
            offerings=draft.offerings,
            stated_customers=draft.stated_customers,
            target_buyer_segments=draft.target_buyer_segments,
            geography_served=draft.geography_served,
            size_signals=draft.size_signals,
            confidence=draft.confidence,
            gaps=draft.gaps,
        )

    # 6. Build agent result
    def _build_result(
        self,
        session: ProfilerSession,
    ) -> ProfileRunResult:

        questions = self.get_missing_fields(session.draft)

        # More information is required.
        if questions:
            return ProfileRunResult(
                status="needs_input",
                questions=questions,
                session=session,
                warnings=session.scrape_warnings,
            )

        profile = self.finalize_profile(session.draft)

        return ProfileRunResult(
            status="completed",
            profile=profile,
            session=session,
            warnings=session.scrape_warnings,
        )
