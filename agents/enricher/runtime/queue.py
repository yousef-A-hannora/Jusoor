"""PostgreSQL job queue for continuous 24/7 enrichment (`enrich.*` schema)."""

import socket
from typing import Any

from shared.schemas.enrichment_schemas import ENRICHABLE_FIELDS, DataLevel, EnrichmentJob

ENRICH_SCHEMA_SQL = """
CREATE SCHEMA IF NOT EXISTS enrich;

CREATE TABLE IF NOT EXISTS enrich.jobs (
    company_id      INTEGER PRIMARY KEY,
    company_key     TEXT NOT NULL,
    tier            TEXT NOT NULL CHECK (tier IN ('silver', 'bronze')),
    priority        INTEGER NOT NULL DEFAULT 100,
    status          TEXT NOT NULL DEFAULT 'queued'
                    CHECK (status IN ('queued', 'running', 'done', 'failed')),
    attempts        INTEGER NOT NULL DEFAULT 0,
    locked_by       TEXT,
    locked_until    TIMESTAMPTZ,
    next_retry_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_error      TEXT,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS enrich_jobs_claim
    ON enrich.jobs (status, priority, next_retry_at)
    WHERE status = 'queued';

CREATE TABLE IF NOT EXISTS enrich.conflicts (
    conflict_id     BIGSERIAL PRIMARY KEY,
    company_id      INTEGER NOT NULL,
    field           TEXT NOT NULL,
    existing_value  TEXT,
    candidate_value TEXT NOT NULL,
    source_url      TEXT,
    snippet         TEXT,
    resolved        BOOLEAN NOT NULL DEFAULT false,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


def init_schema(dsn: str) -> None:
    import psycopg

    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(ENRICH_SCHEMA_SQL)
        conn.commit()


def seed_jobs(dsn: str, tier: DataLevel = "silver", limit: int = 100) -> int:
    """Enqueue Silver (priority 10) or Bronze (priority 50) records not yet queued."""
    if tier == "gold":
        raise ValueError("Only 'silver' or 'bronze' companies are seeded for enrichment.")
    priority = 10 if tier == "silver" else 50
    import psycopg

    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO enrich.jobs (company_id, company_key, tier, priority)
                SELECT c.company_id, c.company_key, c.data_level, %s
                FROM core.companies c
                WHERE c.data_level = %s
                ORDER BY (c.website IS NOT NULL) DESC, c.company_id
                LIMIT %s
                ON CONFLICT (company_id) DO NOTHING
                """,
                (priority, tier, limit),
            )
            inserted = cur.rowcount or 0
        conn.commit()
    return inserted


class PostgresJobQueue:
    """Multi-worker safe queue using SELECT ... FOR UPDATE SKIP LOCKED."""

    def __init__(
        self,
        dsn: str,
        worker_id: str | None = None,
        lease_seconds: int = 180,
        *,
        prioritize_silver: bool = False,
    ):
        self.dsn = dsn
        self.worker_id = worker_id or f"{socket.gethostname()}"
        self.lease_seconds = lease_seconds
        self.prioritize_silver = prioritize_silver

    def claim(self, limit: int = 5) -> list[EnrichmentJob]:
        import psycopg

        jobs: list[EnrichmentJob] = []
        with psycopg.connect(self.dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    WITH next_jobs AS (
                        SELECT company_id
                        FROM enrich.jobs
                        WHERE (status = 'queued' AND next_retry_at <= now())
                           OR (status = 'running' AND locked_until < now())
                        ORDER BY (%s AND tier = 'silver') DESC, priority, next_retry_at, company_id
                        LIMIT %s
                        FOR UPDATE SKIP LOCKED
                    )
                    UPDATE enrich.jobs j
                    SET status = 'running',
                        attempts = j.attempts + 1,
                        locked_by = %s,
                        locked_until = now() + make_interval(secs => %s),
                        updated_at = now()
                    FROM next_jobs n
                    WHERE j.company_id = n.company_id
                    RETURNING j.company_id
                    """,
                    (self.prioritize_silver, limit, self.worker_id, self.lease_seconds),
                )
                ids = [row[0] for row in cur.fetchall()]
                if ids:
                    cur.execute(
                        """
                        SELECT c.company_id, c.company_key, c.company_name, c.country, c.city,
                               c.industry, c.domain, c.website, c.email, c.phone, c.description,
                               c.address, c.data_level
                        FROM core.companies c
                        JOIN enrich.jobs j USING (company_id)
                        WHERE c.company_id = ANY(%s)
                        ORDER BY (%s AND j.tier = 'silver') DESC, j.priority, j.next_retry_at, j.company_id
                        """,
                        (ids, self.prioritize_silver),
                    )
                    for row in cur.fetchall():
                        (
                            cid, ckey, cname, country, city,
                            industry, domain, website, email, phone, desc, addr, level,
                        ) = row
                        known: dict[str, Any] = {
                            "company_name": cname,
                            "country": country,
                            "city": city,
                            "industry": industry,
                            "domain": domain,
                            "website": website,
                            "email": email,
                            "phone": phone,
                            "description": desc,
                            "address": addr,
                        }
                        missing = [f for f in ENRICHABLE_FIELDS if not known.get(f)]
                        jobs.append(
                            EnrichmentJob(
                                company_id=cid,
                                company_key=ckey,
                                company_name=cname,
                                country=country,
                                city=city,
                                known={k: v for k, v in known.items() if v is not None},
                                missing_fields=missing,
                                tier=level,
                            )
                        )
            conn.commit()
        return jobs

    def complete(self, company_id: int) -> None:
        import psycopg

        with psycopg.connect(self.dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE enrich.jobs
                    SET status = 'done', locked_by = NULL, locked_until = NULL,
                        last_error = NULL, updated_at = now()
                    WHERE company_id = %s
                    """,
                    (company_id,),
                )
            conn.commit()

    def defer_quota(self, company_id: int, seconds: float) -> None:
        """Release our lease without charging the job for a provider outage."""
        import psycopg

        with psycopg.connect(self.dsn) as conn:
            conn.execute(
                """
                UPDATE enrich.jobs
                SET status = 'queued', attempts = GREATEST(0, attempts - 1),
                    locked_by = NULL, locked_until = NULL, last_error = 'llm_rate_limited',
                    next_retry_at = now() + make_interval(secs => %s), updated_at = now()
                WHERE company_id = %s AND status = 'running' AND locked_by = %s
                """,
                (max(1.0, seconds), company_id, self.worker_id),
            )

    def fail(self, company_id: int, error: str, *, max_attempts: int = 3) -> None:
        import psycopg

        with psycopg.connect(self.dsn) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE enrich.jobs
                    SET status = CASE WHEN attempts >= %s THEN 'failed' ELSE 'queued' END,
                        locked_by = NULL,
                        locked_until = NULL,
                        last_error = %s,
                        next_retry_at = now() + make_interval(secs => (attempts * 60)),
                        updated_at = now()
                    WHERE company_id = %s
                    """,
                    (max_attempts, error[:500], company_id),
                )
            conn.commit()

    def stats(self) -> dict[str, Any]:
        import psycopg

        with psycopg.connect(self.dsn) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT tier, status, count(*) FROM enrich.jobs GROUP BY 1, 2 ORDER BY 1, 2")
                by_status = [{"tier": r[0], "status": r[1], "count": r[2]} for r in cur.fetchall()]
                cur.execute("SELECT count(*) FROM enrich.conflicts WHERE NOT resolved")
                open_conflicts = cur.fetchone()[0]
        return {"jobs": by_status, "open_conflicts": open_conflicts}
