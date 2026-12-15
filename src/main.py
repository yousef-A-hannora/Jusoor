import asyncio

from dotenv import load_dotenv

from agents.profiler.agent import CompanyProfilerAgent

from src.schemas.input_schemas import CompanyInput

from agents.profiler.scraper import ScraplingWebsiteScraper

from agents.profiler.extractor import ProfileExtractor


async def main():

    load_dotenv()

    scraper = ScraplingWebsiteScraper(max_pages=12)

    extractor = ProfileExtractor()

    profiler = CompanyProfilerAgent(
        scraper=scraper,
        extractor=extractor,
    )

    # Initial company information.
    company_input = CompanyInput(
        website_url="https://natpack.info/en/",
        company_description=(
            "A company specializing in industrial packaging and packaging solutions."
        ),
        business_domain="Industrial packaging",
        products_services=[
            "Flexible packaging",
            "Industrial packaging solutions",
        ],
    )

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

    print("\nCompany Profile Completed!\n")

    if result.profile is not None:
        print(result.profile.model_dump_json(indent=2))


if __name__ == "__main__":
    asyncio.run(main())
