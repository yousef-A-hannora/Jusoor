"""The collector's live Postgres as the identifier's lead pool (read only)."""

import psycopg
from psycopg.rows import dict_row

from shared.db.duckdb_repository import DuckDBLeadRepository, normalize_country_codes


class _PgCursorAdapter:
    """Lets the identifier's DuckDB SQL ('?' placeholders) run on Postgres ('%s'). DuckDB allows a select alias
    (kw_hits) inside ORDER BY expressions, Postgres does not: such a query is wrapped so the alias is a column."""

    def __init__(self, conn):
        self.conn = conn

    def execute(self, query, params=()):
        query = query.replace("?", "%s")
        if "AS kw_hits" in query and "ORDER BY" in query:
            inner, order = query.rsplit("ORDER BY", 1)
            query = "SELECT * FROM (" + inner + ") AS candidates ORDER BY " + order
        return self.conn.execute(query, list(params))


class CollectorLeadRepository(DuckDBLeadRepository):
    """The identifier's repository on the collector's live Postgres (same gold/silver/bronze.companies views and
    analytics.company_sources), read only. Every lead keeps its source_url from the collector."""

    def __init__(self, dsn):
        self.db_path = "postgres"
        self._pg = psycopg.connect(dsn, autocommit=True)
        self._pg.execute("SET default_transaction_read_only = on")
        self._pg.execute("SET statement_timeout = '120s'")
        self._conn = _PgCursorAdapter(self._pg)

    def close(self):
        self._pg.close()

    def count_by_tier(self):
        rows = self._pg.execute("SELECT data_level, count(*) FROM core.companies GROUP BY 1").fetchall()
        names = {"gold": "golden", "silver": "silver", "bronze": "bronze"}
        return {names[level]: int(n) for level, n in rows if level in names}

    def search_by_meaning(self, plan, limit):
        """[(gold lead, similarity 0 to 1)] closest in meaning to the plan's buyers; [] without vectors."""
        from agents.identifier import search

        if self._pg.execute("SELECT to_regclass('core.company_embeddings')").fetchone()[0] is None:
            return []
        if self._pg.execute("SELECT 1 FROM core.company_embeddings LIMIT 1").fetchone() is None:
            return []
        countries = sorted(normalize_country_codes(plan["countries"]))
        found = search.search(self._pg.cursor(row_factory=dict_row), search.buyers(plan), countries, limit)
        similarity = {company_id: value for company_id, value, _ in found}
        rows = self._pg.execute(
            """SELECT company_id, company_key, company_name, country, city, industry, description, email, phone, website,
                      domain, head_count, address, signal_count
               FROM gold.companies WHERE company_id = ANY(%s)""", (list(similarity),)).fetchall()
        return [(lead, similarity[row[0]]) for row, lead in zip(rows, self._records(rows, "golden"))]

    def decision_makers(self, company_keys):
        """{lead id (company_key): [decision maker]}, buyers first. Empty when the database has no such table yet."""
        if not company_keys or self._pg.execute("SELECT to_regclass('core.decision_makers')").fetchone()[0] is None:
            return {}
        rows = self._pg.execute(
            """SELECT d.company_key, d.full_name, d.job_title, d.role_group, d.email, d.phone, d.profile_url, d.source_url
               FROM core.decision_makers d WHERE d.company_key = ANY(%s)
               ORDER BY array_position(ARRAY['procurement', 'owner', 'executive', 'management'], d.role_group),
                        d.full_name""", (list(company_keys),)).fetchall()
        fields = ("full_name", "job_title", "role_group", "email", "phone", "profile_url", "source_url")
        found = {}
        for company_key, *values in rows:
            found.setdefault(company_key, []).append(dict(zip(fields, values)))
        return found

    def _fetch_signals(self, company_keys):
        return {}                       # the collector has no signal table yet
