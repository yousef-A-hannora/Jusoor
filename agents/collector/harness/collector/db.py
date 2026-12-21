"""PostgreSQL connection and schema for the collector. DSN from JUSOOR_PG_DSN."""

import os

import psycopg
from psycopg.rows import dict_row

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SCHEMA_FILE = os.path.join(ROOT, "schema", "collector_pg.sql")
DEFAULT_DSN = "postgresql://jusoor@127.0.0.1:5432/jusoor"


def dsn():
    return os.environ.get("JUSOOR_PG_DSN", DEFAULT_DSN)


def connect(value=None):
    """Autocommit connection returning dict rows. Transactions: `with conn.transaction():`.
    prepare_threshold=None: no server-side prepared statements, so a schema change (init_schema adding a column)
    while the collector runs cannot break its queries ("cached plan must not change result type")."""
    return psycopg.connect(value or dsn(), autocommit=True, row_factory=dict_row, prepare_threshold=None)


def init_schema(conn):
    with open(SCHEMA_FILE, encoding="utf-8") as handle:
        sql = handle.read()
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(7311)")   # two processes starting at once
        conn.execute(sql)
