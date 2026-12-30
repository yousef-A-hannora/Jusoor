"""Developer helper: load a small Bronze/Silver sample into a TEST PostgreSQL database.

Use it to exercise the PostgreSQL queue and writer end to end without touching real data.
The DuckDB snapshot is opened read-only. The target database must be a throwaway one.

    $env:JUSOOR_PG_DSN = "postgresql://jusoor:<password>@127.0.0.1:5434/jusoor"
    py -m agents.enricher.dev_load_test_db --bronze 30 --silver 5
"""

import argparse
import os
from pathlib import Path

import duckdb
import psycopg

from agents.enricher.config import get_enricher_settings

ROOT = Path(__file__).resolve().parents[2]
SCHEMA_SQL = ROOT / "agents" / "collector" / "schema" / "collector_pg.sql"
COLUMNS = [
    "company_id", "company_key", "normalized_name", "company_name", "country", "city", "industry",
    "cr_or_700_number", "trade_license_no", "domain", "website", "email", "phone", "company_stage",
    "head_count", "description", "address", "lat", "lon", "outreach_readiness", "signal_count",
    "source_count", "first_seen_at", "last_seen_at", "data_level",
]


def sample_rows(duckdb_path: str, level: str, count: int, seed: int) -> list[tuple]:
    """Sample rows from a DuckDB level table. Level tables have no `data_level` column, so add it."""
    select_cols = ", ".join(f"'{level}' AS data_level" if c == "data_level" else c for c in COLUMNS)
    con = duckdb.connect(duckdb_path, read_only=True)
    try:
        return con.sql(
            f"""
            SELECT {select_cols}
            FROM {level}.companies
            WHERE company_name IS NOT NULL
              AND length(trim(company_name)) >= 4
              AND country IN ('EG', 'SA', 'AE', 'KW')
            USING SAMPLE {int(count)} ROWS (reservoir, {int(seed)})
            """
        ).fetchall()
    finally:
        con.close()


def main() -> None:
    cfg = get_enricher_settings()
    parser = argparse.ArgumentParser(description="Load a sample into a TEST PostgreSQL database.")
    parser.add_argument("--duckdb", default=cfg.leads_db_path)
    parser.add_argument("--bronze", type=int, default=30)
    parser.add_argument("--silver", type=int, default=5)
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()

    dsn = os.environ.get("JUSOOR_PG_DSN") or cfg.jusoor_pg_dsn
    if not dsn:
        raise SystemExit("Set JUSOOR_PG_DSN to a TEST database first.")

    rows = sample_rows(args.duckdb, "bronze", args.bronze, args.seed)
    rows += sample_rows(args.duckdb, "silver", args.silver, args.seed)

    placeholders = ", ".join(["%s"] * len(COLUMNS))
    insert_sql = (
        f"INSERT INTO core.companies ({', '.join(COLUMNS)}) VALUES ({placeholders}) "
        "ON CONFLICT (company_id) DO NOTHING"
    )
    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:
            cur.execute(SCHEMA_SQL.read_text(encoding="utf-8"))
            cur.executemany(insert_sql, rows)
            cur.execute("SELECT data_level, count(*) FROM core.companies GROUP BY 1 ORDER BY 1")
            counts = cur.fetchall()
        conn.commit()
    print("Loaded sample into core.companies:", counts)


if __name__ == "__main__":
    main()
