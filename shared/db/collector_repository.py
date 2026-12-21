"""The collector's live Postgres as the identifier's lead pool (read only)."""

import psycopg

from shared.db.duckdb_repository import DuckDBLeadRepository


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

    def _fetch_signals(self, company_keys):
        return {}                       # the collector has no signal table yet
