"""The report of the 24/7 agents on the admin dashboard: what is up, what was done today, what is stuck, tokens.

    JUSOOR_TEST_PG_DSN=... python -m pytest tests/test_agent_report.py       (an empty test database: it is wiped)"""

import os

import pytest

DSN = os.environ.get("JUSOOR_TEST_PG_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="set JUSOOR_TEST_PG_DSN to an empty test database")
os.environ["JUSOOR_AUTO_WORKERS"] = "0"

from shared import admin, agent_report  # noqa: E402
from shared.config import use_collector  # noqa: E402
from shared.db.setup import connect, setup  # noqa: E402

use_collector()
from harness.collector import control, discovery  # noqa: E402


@pytest.fixture
def conn():
    with connect(DSN) as conn:
        for schema in ("app", "work", "crawl", "staging", "core", "gold", "silver", "bronze", "analytics", "meta", "discovery"):
            conn.execute("DROP SCHEMA IF EXISTS " + schema + " CASCADE")
        setup(conn)
        yield conn


def company(conn, number, level="silver", seen="now()"):
    return conn.execute(f"""INSERT INTO core.companies (company_key, normalized_name, company_name, country, data_level, outreach_readiness,
                                                        first_seen_at)
                            VALUES (%s, %s, %s, 'EG', %s, 'seed', {seen}) RETURNING company_id""",
                        (f"n:{number}", f"co {number}", f"Company {number}", level)).fetchone()["company_id"]


def job(conn, kind, key, state="queued", run_after="now()", error=None, finished="NULL", lease="NULL"):
    conn.execute(f"""INSERT INTO work.jobs (kind, key, state, run_after, error, finished_at, lease_until)
                     VALUES (%s, %s, %s, {run_after}, %s, {finished}, {lease})""", (kind, str(key), state, error))


def alive(conn, *names):
    for name in names:
        admin.record_heartbeat(conn, name + "-1", name)


def test_an_empty_database_has_every_agent_down_and_all_zero(conn):
    out = agent_report.report(conn)
    assert list(out["agents"]) == ["collector", "enricher", "signal_collector", "embedder"]
    assert {a["status"] for a in out["agents"].values()} == {"down"}
    assert out["tokens"]["total"] == {"calls": 0, "tokens_in": 0, "tokens_out": 0, "usd": 0.0}


def test_up_paused_and_down(conn):
    alive(conn, "enricher", "embedder")
    admin.record_heartbeat(conn, "collector-1", "collector", state="paused")
    conn.execute("UPDATE work.agent_instances SET heartbeat_at = now() - interval '5 minutes' WHERE agent_name = 'embedder'")
    agents = agent_report.report(conn)["agents"]
    assert agents["enricher"]["status"] == "up" and agents["enricher"]["instances"] == 1
    assert agents["collector"]["status"] == "paused" and agents["embedder"]["status"] == "down"


def test_new_companies_of_today_by_level(conn):
    company(conn, 1, "gold"), company(conn, 2, "bronze"), company(conn, 3, "bronze")
    company(conn, 4, "gold", "now() - interval '2 days'")
    assert agent_report.report(conn)["agents"]["collector"]["today"]["new_companies"] == {"total": 3, "gold": 1, "silver": 0, "bronze": 2}


def test_what_the_enricher_did_today(conn):
    one, two, old = company(conn, 1), company(conn, 2), company(conn, 3)
    for who, result, when in ((one, "enriched", "now()"), (two, "not_found", "now()"), (old, "enriched", "now() - interval '2 days'")):
        conn.execute(f"INSERT INTO core.enrichment_state (company_id, result, last_try_at) VALUES (%s, %s, {when})", (who, result))
    conn.execute("INSERT INTO analytics.level_changes (company_id, company_key, from_level, to_level) VALUES (%s, 'n:1', 'silver', 'gold')", (one,))
    conn.execute("INSERT INTO analytics.level_changes (company_id, company_key, to_level) VALUES (%s, 'n:3', 'gold')", (old,))
    assert agent_report.report(conn)["agents"]["enricher"]["today"] == {
        "done": 2, "enriched": 1, "partial": 0, "not_found": 1, "other": 0, "became_gold": 1}


def test_stuck_is_late_or_abandoned_and_not_what_waits_for_its_time(conn):
    alive(conn, "enricher")
    job(conn, "enrich", 1, run_after="now() - interval '2 hours'")                                   # late
    job(conn, "enrich", 2, state="running", lease="now() - interval '20 minutes'")                  # its worker died
    job(conn, "enrich", 3, run_after="now() + interval '5 hours'", error="the web search is not available")    # put off
    job(conn, "enrich", 4)                                                                           # waits for its turn
    job(conn, "enrich", 5, state="running", lease="now() + interval '9 minutes'")
    job(conn, "enrich", 6, state="failed", finished="now()", error="boom")
    job(conn, "enrich", 7, state="failed", finished="now() - interval '3 days'", error="old")
    agent = agent_report.report(conn)["agents"]["enricher"]
    assert agent["queue"] == {"waiting": 1, "running": 1, "stuck": 2, "put_off": 1, "failed_today": 1}
    assert agent["status"] == "problem" and agent["problems"]


def test_a_busy_queue_is_not_a_problem(conn):
    """500 jobs put in two hours ago are not stuck while the agent still finishes some."""
    alive(conn, "enricher")
    job(conn, "enrich", 1, run_after="now() - interval '2 hours'")
    job(conn, "enrich", 2, state="done", finished="now() - interval '1 minute'")
    agent = agent_report.report(conn)["agents"]["enricher"]
    assert agent["queue"]["stuck"] == 0 and agent["queue"]["waiting"] == 1 and agent["status"] == "up"


def test_signals_and_their_feeds(conn):
    alive(conn, "signal_collector")
    company(conn, 1)
    conn.execute("""INSERT INTO analytics.fact_signal (company_key, signal_type, evidence, evidence_url, source)
                    VALUES ('n:1', 'expansion', 'opens', 'https://a.co/1', 'x')""")
    conn.execute("INSERT INTO analytics.signal_checks (company_key, found) VALUES ('n:1', 1)")
    conn.execute("""INSERT INTO analytics.signal_feed_state (feed_name, kind, url, consecutive_failures, last_error, enabled)
                    VALUES ('good', 'rss_news', 'https://a', 0, NULL, true), ('blocked', 'rss_news', 'https://b', 5, 'http_403', true),
                           ('off', 'rss_news', 'https://c', 5, 'x', false)""")
    agent = agent_report.report(conn)["agents"]["signal_collector"]
    assert agent["today"] == {"new_signals": 1, "companies_checked": 1, "feeds_ok": 1, "feeds_stopped": 1}
    assert agent["status"] == "problem" and "blocked" in str(agent["problems"])


def test_the_embedder_counts_checks(conn):
    alive(conn, "embedder")
    for number, result in enumerate(("ok", "cured", "failed"), 1):
        conn.execute("INSERT INTO core.quality_checks (company_id, version, text_hash, result) VALUES (%s, 1, 'x', %s)",
                     (company(conn, number), result))
    job(conn, "embed", 1, state="done", finished="now()")
    assert agent_report.report(conn)["agents"]["embedder"]["today"] == {"done": 1, "checked": 3, "cured": 1, "sent_back": 1}


def test_tokens_of_today_for_each_agent(conn, monkeypatch):
    monkeypatch.setenv("LLM_DATA_USD", "150")
    monkeypatch.setenv("LLM_TOTAL_USD", "")
    conn.execute("""INSERT INTO work.llm_spend (day, agent, model, calls, tokens_in, tokens_out, usd) VALUES
                    ((now() AT TIME ZONE 'utc')::date, 'enricher', 'a', 10, 1000, 200, 0.5),
                    ((now() AT TIME ZONE 'utc')::date, 'enricher', 'b', 1, 100, 20, 0.1),
                    ((now() AT TIME ZONE 'utc')::date, 'signal-collector', 'a', 2, 50, 5, 0.01),
                    ((now() AT TIME ZONE 'utc')::date, 'scorer', 'a', 3, 30, 3, 0.02),
                    ((now() AT TIME ZONE 'utc')::date - 1, 'enricher', 'a', 99, 9999, 999, 9)""")
    out = agent_report.report(conn)
    assert out["agents"]["enricher"]["tokens"] == {"calls": 11, "tokens_in": 1100, "tokens_out": 220, "usd": 0.6}
    assert out["agents"]["signal_collector"]["tokens"]["calls"] == 2, "the gateway writes it with a dash"
    assert out["tokens"]["others"] == {"scorer": {"calls": 3, "tokens_in": 30, "tokens_out": 3, "usd": 0.02}}
    assert out["tokens"]["total"]["usd"] == 0.63 and out["tokens"]["total"]["calls"] == 16
    assert out["credit"] == {"data_used": 9.61, "data_limit": 150.0, "all_used": 9.63, "all_limit": 200.0}, "of all days"


def test_the_collector_says_when_the_web_search_is_broken(conn, monkeypatch):
    alive(conn, "collector")
    monkeypatch.setattr(discovery, "seed_rule_sources", lambda conn: 0)
    monkeypatch.setattr(discovery, "latest_cc_index", lambda: None)
    monkeypatch.setattr(discovery, "search_problem", lambda base=None: "unrelated results")
    control.invalidate()
    discovery.run(conn, log=lambda m: None)
    agent = agent_report.report(conn)["agents"]["collector"]
    assert agent["status"] == "problem" and "unrelated results" in str(agent["problems"])
    monkeypatch.setattr(discovery, "search_problem", lambda base=None: None)
    monkeypatch.setattr(discovery, "search_pass", lambda *a, **k: {})
    discovery.run(conn, log=lambda m: None)
    assert agent_report.report(conn)["agents"]["collector"]["status"] == "up"


def test_only_an_admin_reads_it(conn, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("JUSOOR_PG_DSN", DSN)
    monkeypatch.setenv("ADMIN_EMAIL", "boss@jusoor.test")
    monkeypatch.setenv("ADMIN_PASSWORD", "a-long-test-secret")
    from api.main import app
    admin.seed_admin(conn)
    client = TestClient(app)
    assert client.get("/admin/agents/report").status_code in (401, 403)
    assert client.post("/auth/register", json={"email": "user@client.co", "password": "password123"}).status_code == 201
    user = client.post("/auth/login", json={"email": "user@client.co", "password": "password123"}).json()["access_token"]
    assert client.get("/admin/agents/report", headers={"Authorization": "Bearer " + user}).status_code == 403
    boss = client.post("/admin/login", json={"email": "boss@jusoor.test", "password": "a-long-test-secret"}).json()["access_token"]
    answer = client.get("/admin/agents/report", headers={"Authorization": "Bearer " + boss})
    assert answer.status_code == 200 and set(answer.json()["agents"]) == set(admin.AGENT_NAMES)
