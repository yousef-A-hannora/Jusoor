"""Gated enrichment writers: DryRun, append-only JSONL, and safe PostgreSQL COALESCE writer."""

import json
import logging
from pathlib import Path
from threading import Lock
from typing import Protocol

from shared.schemas.enrichment_schemas import EnrichmentJob, EnrichmentResult

log = logging.getLogger(__name__)


class ResultWriter(Protocol):
    def write(self, job: EnrichmentJob, result: EnrichmentResult) -> None: ...


class DryRunWriter:
    """No-op writer used by Gold hold-out evaluation."""

    def write(self, job: EnrichmentJob, result: EnrichmentResult) -> None:
        return None


class JsonlWriter:
    """Append-only staging file for reviewing enriched patches before merging into DuckDB/PG."""

    def __init__(self, path: str | Path = "data/enricher/results.jsonl"):
        self._lock = Lock()
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, job: EnrichmentJob, result: EnrichmentResult) -> None:
        payload = {
            "company_id": job.company_id,
            "company_key": job.company_key,
            "company_name": job.company_name,
            **result.model_dump(),
        }
        with self._lock, self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False) + "\n")


class PostgresWriter:
    """Single gated PostgreSQL writer: fill NULLs only, log provenance, never overwrite silently."""

    def __init__(
        self, dsn: str, run_id: str = "enricher-v1", *, disable_verification: bool = False
    ):
        self.dsn = dsn
        self.run_id = run_id
        self.disable_verification = disable_verification

    def write(self, job: EnrichmentJob, result: EnrichmentResult) -> None:
        if job.dry_run or not (result.filled or result.conflicts):
            return
        import psycopg

        filled = {k: v.value for k, v in result.filled.items()}
        policy = result.verification
        apply_verification = bool(policy) and not self.disable_verification
        identity_unverified = apply_verification and policy.get("identity_status") != "verified"
        description_only = (
            identity_unverified
            and job.tier == "silver"
            and "description" in filled
            and policy.get("description_supported_without_verified_identity", False)
        )
        if identity_unverified and not description_only:
            log.info(
                "company_id=%s postgres_write=skipped identity_status=%s blockers=%s",
                job.company_id,
                policy.get("identity_status"),
                policy.get("blocking_reasons"),
            )
            return
        conflicts = result.conflicts
        if description_only:
            filled = {"description": filled["description"]}
            conflicts = []
        elif apply_verification:
            if "description_needs_review" in policy.get("blocking_reasons", []):
                filled.pop("description", None)
            approved = set(policy["verified_contact_ids"])
            for key in ("phone", "email"):
                if not any(i["id"] in approved and i["field"] == key for i in result.evidence_store):
                    filled.pop(key, None)
        if self.disable_verification:
            eligible_tier = result.new_level
        elif description_only:
            eligible_tier = "silver"
        else:
            eligible_tier = policy.get("proposed_tier", job.tier)
        source_url = next((result.filled[k].source_url for k in filled), None)
        stored = None

        with psycopg.connect(self.dsn) as conn:
            with conn.cursor() as cur:
                if filled:
                    cur.execute(
                        """
                        UPDATE core.companies
                        SET
                            website      = COALESCE(website,     %(website)s),
                            domain       = COALESCE(domain,      %(domain)s),
                            phone        = COALESCE(phone,       %(phone)s),
                            email        = COALESCE(email,       %(email)s),
                            industry     = COALESCE(industry,    %(industry)s),
                            description  = COALESCE(description, %(description)s),
                            city         = COALESCE(city,        %(city)s),
                            address      = COALESCE(address,     %(address)s),
                            source_count = source_count + 1,
                            last_seen_at = now(),
                            data_level   = CASE
                                WHEN data_level = 'gold' THEN 'gold'
                                WHEN %(eligible)s = 'gold' THEN 'gold'
                                WHEN data_level = 'silver' OR %(eligible)s = 'silver' THEN 'silver'
                                ELSE 'bronze' END
                        WHERE company_id = %(company_id)s
                          AND (NOT %(description_only)s OR (data_level = 'silver' AND description IS NULL))
                        RETURNING data_level
                        """,
                        {
                            "eligible": eligible_tier,
                            "description_only": description_only,
                            "company_id": job.company_id,
                            "website": filled.get("website"),
                            "domain": filled.get("domain"),
                            "phone": filled.get("phone"),
                            "email": filled.get("email"),
                            "industry": filled.get("industry"),
                            "description": filled.get("description"),
                            "city": filled.get("city"),
                            "address": filled.get("address"),
                        },
                    )
                    stored = cur.fetchone()
                if stored:
                    cur.execute(
                        """
                        INSERT INTO analytics.company_sources
                            (company_key, source, source_record_id, collected_at, source_url)
                        VALUES (%s, 'agent4_enrichment', %s, now(), %s)
                        ON CONFLICT (company_key, source, source_record_id) DO NOTHING
                        """,
                        (job.company_key, f"{self.run_id}:{job.company_id}", source_url),
                    )
                for conflict in conflicts:
                    cur.execute(
                        """
                        INSERT INTO enrich.conflicts
                            (company_id, field, existing_value, candidate_value, source_url, snippet)
                        VALUES (%s, %s, %s, %s, %s, %s)
                        """,
                        (
                            job.company_id,
                            conflict.field,
                            conflict.existing_value,
                            conflict.candidate_value,
                            conflict.source_url,
                            conflict.snippet,
                        ),
                    )
            conn.commit()
        log.info(
            "company_id=%s postgres_company_updated=%s stored_tier=%s approved_fields=%s "
            "description_only=%s verification_disabled=%s conflicts_logged=%d",
            job.company_id,
            stored is not None,
            stored[0] if stored else None,
            sorted(filled),
            description_only,
            self.disable_verification,
            len(conflicts),
        )
