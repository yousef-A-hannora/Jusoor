"""python -m shared.db.setup : create the whole schema (collector, queue, clients, embeddings). Safe to repeat.

DSN from JUSOOR_PG_DSN. Without the pgvector extension the embeddings table is left out and everything else works."""

from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from shared.config import COLLECTOR_DIR, pg_dsn

SQL_DIR = Path(__file__).resolve().parent / "sql"


def connect(dsn=None):
    """Autocommit, dict rows; prepare_threshold=None: a schema change cannot break a running service's queries."""
    return psycopg.connect(dsn or pg_dsn(), autocommit=True, row_factory=dict_row, prepare_threshold=None)


def setup(conn):
    """Returns True when embeddings are available."""
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(7311)")          # the collector's init takes the same lock
        conn.execute((COLLECTOR_DIR / "schema" / "collector_pg.sql").read_text(encoding="utf-8"))
        conn.execute((SQL_DIR / "app.sql").read_text(encoding="utf-8"))
        conn.execute((SQL_DIR / "signals.sql").read_text(encoding="utf-8"))
        conn.execute((SQL_DIR / "quality.sql").read_text(encoding="utf-8"))
        conn.execute((SQL_DIR / "judge.sql").read_text(encoding="utf-8"))
        conn.execute((SQL_DIR / "odoo.sql").read_text(encoding="utf-8"))
        conn.execute((SQL_DIR / "admin.sql").read_text(encoding="utf-8"))
    if conn.execute("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'").fetchone() is None:
        return False
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(7311)")
        conn.execute((SQL_DIR / "embeddings.sql").read_text(encoding="utf-8"))
    return True


if __name__ == "__main__":
    from shared.admin import seed_admin

    with connect() as connection:
        ready = setup(connection)
        seeded = seed_admin(connection)
    print(
        "schema ready; embeddings "
        + ("ready" if ready else "off (no pgvector extension in this Postgres image)")
        + (f"; admin ready ({seeded['email']})" if seeded["email"] else "; no admin account (set ADMIN_PASSWORD)")
    )
