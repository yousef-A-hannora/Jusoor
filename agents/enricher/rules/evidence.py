"""Merge verified fields without replacing existing company data."""

from typing import Any

from agents.enricher.rules.sources import is_official_candidate, phone_contradicts_country
from shared.schemas.enrichment_schemas import FieldConflict, FieldEvidence


def merge_evidence(
    target: dict[str, FieldEvidence],
    conflicts: list[FieldConflict],
    known: dict[str, Any],
    new_items: dict[str, FieldEvidence],
    notes: list[str],
) -> None:
    for field, evidence in new_items.items():
        if field == "phone" and phone_contradicts_country(evidence.value, known.get("country")):
            notes.append(f"phone_country_mismatch: {evidence.source_url}")
            continue
        if field in ("website", "domain") and not is_official_candidate(evidence.value):
            notes.append(f"unofficial_site: {evidence.source_url}")
            continue
        existing = known.get(field)
        if existing:
            if str(existing).strip().lower() != evidence.value.strip().lower():
                conflicts.append(
                    FieldConflict(
                        field=field,
                        existing_value=str(existing),
                        candidate_value=evidence.value,
                        source_url=evidence.source_url,
                        snippet=evidence.snippet,
                    )
                )
            continue
        if field not in target:
            target[field] = evidence
