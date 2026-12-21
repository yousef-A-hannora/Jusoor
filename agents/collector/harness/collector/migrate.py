"""One-time copy of the DuckDB warehouse (analytics.companies, analytics.company_sources) into PostgreSQL.
company_id and company_key are kept, so ids never change. Runs only into empty tables."""

import duckdb

COMPANY_COLUMNS = ["company_id", "company_key", "normalized_name", "company_name", "country", "city", "industry",
                   "cr_or_700_number", "trade_license_no", "domain", "website", "email", "phone", "company_stage",
                   "head_count", "description", "address", "lat", "lon", "outreach_readiness", "signal_count",
                   "source_count", "first_seen_at", "last_seen_at", "data_level"]
SOURCE_COLUMNS = ["company_key", "source", "source_record_id", "collected_at", "source_url"]


def copy_table(duck, conn, select_sql, target, columns, batch=50000):
    count = 0
    cursor = duck.execute(select_sql)
    with conn.cursor() as pg:
        with pg.copy("COPY " + target + " (" + ", ".join(columns) + ") FROM STDIN") as copy:
            while True:
                rows = cursor.fetchmany(batch)
                if not rows:
                    break
                for row in rows:      # PostgreSQL text cannot hold NUL bytes (some source rows have them)
                    copy.write_row([v.replace("\x00", "") if isinstance(v, str) else v for v in row])
                count += len(rows)
    return count


def from_duckdb(conn, duckdb_path):
    existing = conn.execute("SELECT count(*) AS n FROM core.companies").fetchone()["n"]
    if existing:
        return {"skipped": "core.companies already has " + str(existing) + " rows"}
    duck = duckdb.connect(duckdb_path, read_only=True)
    try:
        cols = [row[0] for row in duck.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = 'analytics' "
            "AND table_name = 'companies'").fetchall()]
        select = []
        for name in COMPANY_COLUMNS:
            if name in ("first_seen_at", "last_seen_at"):
                select.append("TRY_CAST(" + name + " AS TIMESTAMPTZ)" if name in cols else "now()")
            elif name in cols:
                select.append(name)
            else:
                select.append("NULL")
        with conn.transaction():
            companies = copy_table(duck, conn, "SELECT " + ", ".join(select) + " FROM analytics.companies",
                                   "core.companies", COMPANY_COLUMNS)
            sources = copy_table(duck, conn,
                                 "SELECT company_key, source, coalesce(CAST(source_record_id AS VARCHAR), ''), "
                                 "TRY_CAST(collected_at AS TIMESTAMPTZ), source_url FROM (SELECT DISTINCT ON "
                                 "(company_key, source, coalesce(CAST(source_record_id AS VARCHAR), '')) * "
                                 "FROM analytics.company_sources)",
                                 "analytics.company_sources", SOURCE_COLUMNS)
            conn.execute("SELECT setval('core.company_id_seq', (SELECT max(company_id) FROM core.companies))")
    finally:
        duck.close()
    return {"companies": companies, "company_sources": sources}
