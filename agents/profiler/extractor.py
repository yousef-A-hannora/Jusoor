import json
import os
import re

from dotenv import load_dotenv
from shared.tracing import AsyncOpenAI, trace_metadata
from shared.prompts import get_prompt

from shared.schemas.input_schemas import (
    CompanyInput,
    CompanyProfileDraft,
    SourceDocument,
)
from agents.profiler.prompts import SYSTEM_PROMPT

load_dotenv()


class ProfileExtractor:

    def __init__(
        self,
        model: str | None = None,
    ):

        api_key = os.getenv("OPENROUTER_API_KEY")

        if not api_key:
            raise ValueError("OPENROUTER_API_KEY is missing.")

        self.client = AsyncOpenAI(
            api_key=api_key,
            base_url=(
                os.getenv("OPENROUTER_BASE_URL")
                or "https://openrouter.ai/api/v1"
            ),
            timeout=25.0,
            max_retries=1,
        )

        self.model = model or os.getenv(
            "PROFILE_MODEL",
            "openrouter/free",
        )

    async def extract(
        self,
        company_input: CompanyInput,
        sources: list[SourceDocument],
        previous_draft: CompanyProfileDraft | None = None,
        clarifications: dict[str, str] | None = None,
    ) -> CompanyProfileDraft:

        output_language = (os.getenv("DEFAULT_OUTPUT_LANGUAGE") or "ar").strip().lower()
        if output_language not in ("ar", "en"):
            output_language = "ar"

        payload = {
            "output_language": output_language,

            "company_input": company_input.model_dump(
                mode="json"
            ),

            "sources": [
                source.model_dump(mode="json")
                for source in sources
            ],

            "previous_draft": (
                previous_draft.model_dump(mode="json")
                if previous_draft
                else None
            ),

            "user_clarifications": clarifications or {},

            "required_output_schema": (
                CompanyProfileDraft.model_json_schema()
            ),
        }
        system_prompt = get_prompt("jusoor/profiler/company-profile", SYSTEM_PROMPT)

        response = await self.client.chat.completions.create(
            name="extract-company-profile",
            metadata=trace_metadata(),
            **system_prompt.trace_kwargs,
            model=self.model,

            temperature=0,

            response_format={
                "type": "json_object"
            },

            messages=[
                {
                    "role": "system",
                    "content": system_prompt.text,
                },
                {
                    "role": "user",
                    "content": (
                        "Analyze the following company information "
                        "and return a JSON company profile.\n\n"
                        + json.dumps(
                            payload,
                            ensure_ascii=False,
                            indent=2,
                        )
                    ),
                },
            ],
        )

        if not response.choices:
            raise ValueError("The LLM returned no choices.")

        content = response.choices[0].message.content

        if not content:
            raise ValueError(
                "The LLM returned an empty response."
            )

        cleaned = content.strip()
        if cleaned.startswith("```"):
            cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
            cleaned = re.sub(r"\s*```$", "", cleaned)

        # Validate the LLM's output against the Pydantic schema.
        draft = CompanyProfileDraft.model_validate_json(
            cleaned
        )

        return draft
