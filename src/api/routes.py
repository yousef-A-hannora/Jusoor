import logging
import time

from fastapi import APIRouter, HTTPException, Request

from src.schemas.input_schemas import CompanyInput
from src.schemas.output_schemas import CompanyProfileDraft

from src.agents.profiler.agent import CompanyProfilerAgent

from src.agents.profiler.scraper import ScraplingWebsiteScraper

from src.agents.profiler.extractor import ProfileExtractor

from src.core.utils import save_profile
from src.core.config import get_settings

route = APIRouter()
logger = logging.getLogger("jusoor.api")


@route.get("/health/live")
def check_health():
    return {"status": "process is up"}

@route.post("/input/{user_id}", response_model=CompanyProfileDraft)
async def get_user_query(request: Request, company_input: CompanyInput) -> CompanyProfileDraft:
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
