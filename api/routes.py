import logging
import time

import duckdb
from fastapi import APIRouter, HTTPException, Request

from shared.schemas.input_schemas import CompanyInput
from shared.schemas.lead_schemas import LeadMatchRequest, LeadMatchResponse
from shared.schemas.output_schemas import CompanyProfileDraft

from agents.identifier.matcher import LeadMatcherAgent
from agents.profiler.agent import CompanyProfilerAgent
from agents.profiler.extractor import ProfileExtractor

from shared.utils import save_profile
from shared.config import get_settings
from shared.db.duckdb_repository import DuckDBLeadRepository
from shared.db.lead_repository import LeadRepository


def _open_lead_repository(db_path: str):
    if db_path.startswith("postgresql://"):          # the collector's live database, as in the workflow
        from shared.db.collector_repository import CollectorLeadRepository
        try:
            return CollectorLeadRepository(db_path)
        except Exception as exc:                     # never show the DSN: it holds the password
            raise HTTPException(status_code=503, detail="Collector database unavailable") from exc
    if db_path.endswith(".duckdb"):
        return DuckDBLeadRepository(db_path=db_path)
    return LeadRepository(db_path=db_path)

route = APIRouter()
logger = logging.getLogger("jusoor.api")


@route.get("/health/live")
def check_health():
    return {"status": "process is up"}

@route.post("/input/{user_id}", response_model=CompanyProfileDraft)
async def get_user_query(request: Request, company_input: CompanyInput) -> CompanyProfileDraft:
    from agents.profiler.scraper import ScraplingWebsiteScraper

    settings = get_settings()

    scraper = ScraplingWebsiteScraper(max_pages=12)

    extractor = ProfileExtractor()

    profiler = CompanyProfilerAgent(
        scraper=scraper,
        extractor=extractor,
    )

    # Initial company information.
    
    # CompanyInput(
    #     website_url="https://natpack.info/en/",
    #     company_description=(
    #         "A company specializing in industrial packaging and packaging solutions."
    #     ),
    #     business_domain="Industrial packaging",
    #     products_services=[
    #         "Flexible packaging",
    #         "Industrial packaging solutions",
    #     ],
    # )

    result = await profiler.start(company_input)

    # Interactive clarification loop.
    while result.status == "needs_input":
        print("\nMissing company information:\n")

        for question in result.questions:
            print(f"\n{question.question}")

        answers = {}

        for question in result.questions:
            answers[question.field] = input(f"\n{question.field}: ")

        # Resume profiling with user answers.
        assert result.session is not None
        result = await profiler.resume(
            session=result.session,
            answers=answers,
        )

    if result.profile is None:
        raise HTTPException(status_code=500, detail="Company profile was not generated")

    await save_profile(result=result, settings=settings)

    logger.info("\nCompany Profile Completed!\n")

    return CompanyProfileDraft(**result.profile.model_dump())


@route.get("/leads/stats")
def get_leads_stats():
    settings = get_settings()
    try:
        repo = _open_lead_repository(settings.leads_db_path)
    except (duckdb.IOException, FileNotFoundError, OSError) as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Leads database unavailable: {exc}",
        ) from exc
    try:
        return {"db_path": repo.db_path, "counts": repo.count_by_tier()}
    finally:
        repo.close()


@route.post("/leads/match", response_model=LeadMatchResponse)
async def match_leads(payload: LeadMatchRequest) -> LeadMatchResponse:
    settings = get_settings()
    try:
        repo = _open_lead_repository(settings.leads_db_path)
    except (duckdb.IOException, FileNotFoundError, OSError) as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Leads database unavailable: {exc}",
        ) from exc
    try:
        agent = LeadMatcherAgent(
            repository=repo,
            model=settings.leads_model,
            api_key=settings.openrouter_api_key.get_secret_value(),
        )
        return await agent.match(
            profile=payload.company_profile,
            total_leads=payload.total_leads,
            use_llm=payload.use_llm,
        )
    finally:
        repo.close()
