"""Create or update the production prompt versions used by Jusoor's runtime agents."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env", override=False)

from langfuse import get_client  # noqa: E402

from agents.enricher.prompts import (  # noqa: E402
    COMPANY_ENRICHMENT_PROMPT,
    FIELD_EXTRACT_PROMPT,
    IDENTITY_JUDGE_PROMPT,
)
from agents.identifier.prompts import BATCH_SCORING_PROMPT, CATEGORY_EXPANSION_PROMPT  # noqa: E402
from agents.profiler.prompts import SYSTEM_PROMPT  # noqa: E402
from agents.scorer.prompts import (  # noqa: E402
    BATCH_EVIDENCE_FIT_PROMPT,
    BATCH_NARRATIVE_PROMPT,
    EVIDENCE_FIT_PROMPT,
    NARRATIVE_PROMPT,
    RUBRIC_PROMPT,
    SIGNAL_VERIFY_PROMPT,
)

PROMPTS = {
    "jusoor/profiler/company-profile": SYSTEM_PROMPT,
    "jusoor/identifier/expand-company-categories": CATEGORY_EXPANSION_PROMPT,
    "jusoor/identifier/score-company-match-batch": BATCH_SCORING_PROMPT,
    "jusoor/scorer/build-rubric": RUBRIC_PROMPT,
    "jusoor/scorer/evidence-fit": EVIDENCE_FIT_PROMPT,
    "jusoor/scorer/batch-evidence-fit": BATCH_EVIDENCE_FIT_PROMPT,
    "jusoor/scorer/narrative": NARRATIVE_PROMPT,
    "jusoor/scorer/batch-narrative": BATCH_NARRATIVE_PROMPT,
    "jusoor/scorer/verify-signals": SIGNAL_VERIFY_PROMPT,
    "jusoor/enricher/company-enrichment": COMPANY_ENRICHMENT_PROMPT,
    "jusoor/enricher/extract-fields": FIELD_EXTRACT_PROMPT,
    "jusoor/enricher/judge-official-page": IDENTITY_JUDGE_PROMPT,
}
PROMPT_VARIABLES = {
    "jusoor/enricher/extract-fields": {
        "missing_fields": ["industry", "description"],
        "company_name": "Example Company",
        "country": "EG",
        "evidence": "[0] Example company makes packaging.",
    },
    "jusoor/enricher/judge-official-page": {
        "company_name": "Example Company",
        "location": "Cairo, Egypt",
        "hints_block": "",
        "candidates": "[]",
    },
}


def is_not_found(error: Exception) -> bool:
    response = getattr(error, "response", None)
    status = getattr(error, "status_code", None) or getattr(response, "status_code", None)
    message = str(error).lower()
    return status == 404 or "404" in message or "not found" in message or "does not exist" in message


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--env-file",
        type=Path,
        default=ROOT / ".env",
        help="environment file with credentials for the target Langfuse project (default: .env)",
    )
    args = parser.parse_args()
    load_dotenv(args.env_file, override=True)
    if not os.environ.get("LANGFUSE_PUBLIC_KEY") or not os.environ.get("LANGFUSE_SECRET_KEY"):
        raise SystemExit("Set LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY in .env first.")
    client = get_client()
    created = updated = unchanged = 0
    for name, body in PROMPTS.items():
        current = None
        try:
            current = client.get_prompt(name, label="production", type="text")
        except Exception as exc:
            if not is_not_found(exc):
                raise RuntimeError(f"Could not read Langfuse prompt {name}: {type(exc).__name__}") from exc
        if current is not None and current.prompt == body:
            compiled = current.compile(**PROMPT_VARIABLES.get(name, {}))
            if not isinstance(compiled, str) or "{{" in compiled:
                raise RuntimeError(f"Prompt variables did not compile for {name}.")
            print(f"unchanged  {name} v{current.version}")
            unchanged += 1
            continue
        prompt = client.create_prompt(
            name=name,
            type="text",
            prompt=body,
            labels=["production"],
            commit_message="Migrate the runtime prompt from the Jusoor codebase",
        )
        compiled = prompt.compile(**PROMPT_VARIABLES.get(name, {}))
        if not isinstance(compiled, str) or "{{" in compiled:
            raise RuntimeError(f"Prompt variables did not compile for {name}.")
        action = "updated" if current is not None else "created"
        print(f"{action:9}  {name} v{prompt.version}")
        if current is None:
            created += 1
        else:
            updated += 1
    print(f"Done: {created} created, {updated} updated, {unchanged} unchanged.")


if __name__ == "__main__":
    main()
