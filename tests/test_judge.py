"""The quality judge: samples, planted mistakes, what it saves. The model is a stand-in, the database is real.

    JUSOOR_TEST_PG_DSN=... python -m pytest tests/test_judge.py       (an empty test database: it is wiped)"""

import asyncio
import os

import pytest

DSN = os.environ.get("JUSOOR_TEST_PG_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="set JUSOOR_TEST_PG_DSN to an empty test database")

from agents.judge import judge  # noqa: E402
from shared.db.setup import connect, setup  # noqa: E402

ENRICHER, SIGNALS = judge.AGENTS


@pytest.fixture
def conn():
    with connect(DSN) as conn:
        for schema in ("app", "work", "crawl", "staging", "core", "gold", "silver", "bronze", "analytics", "meta", "discovery"):
            conn.execute("DROP SCHEMA IF EXISTS " + schema + " CASCADE")
        setup(conn)
        for n in range(30):
            company = conn.execute(
                """INSERT INTO core.companies (company_key, normalized_name, company_name, country, data_level, outreach_readiness)
                   VALUES (%s, %s, %s, 'EG', 'silver', 'seed') RETURNING company_id""", (f"n:{n}", f"co {n}", f"Company {n}")).fetchone()["company_id"]
            conn.execute("""INSERT INTO core.enrichments (company_id, field, value, source_url, snippet, confidence, status)
                            VALUES (%s, 'description', %s, 'https://a.co', %s, 0.9, 'accepted')""", (company, f"Makes part {n}.", f"We make part {n}"))
            conn.execute("""INSERT INTO analytics.fact_signal (company_key, signal_type, evidence, evidence_url, source, quote)
                            VALUES (%s, 'expansion', %s, %s, 'test', 'opens')""", (f"n:{n}", f"Company {n} opens a factory.", f"https://a.co/{n}"))
        yield conn


def answers(monkeypatch, decide):
    asked = []

    async def ask_json(prompt, shown, model=None, max_tokens=900):
        asked.append((prompt, shown, model))
        return decide(shown)
    monkeypatch.setattr(judge.llm, "ask_json", ask_json)
    return asked


def good_judge(shown):
    if "value" in shown:
        right = shown["value"].split()[-1].strip(".") == shown["source_text"].split()[-1]
    else:
        right = "opens a factory" in shown["summary"]
    return {"verdict": "right" if right else "wrong", "reason": "because"}


def run(conn, agent):
    return asyncio.run(judge.run_agent(conn, agent))


@pytest.mark.parametrize("agent", judge.AGENTS, ids=lambda a: a.name)
def test_a_good_day(conn, monkeypatch, agent):
    asked = answers(monkeypatch, good_judge)
    out = run(conn, agent)
    assert out == {"judged": 20, "correct": 20, "wrong": 0, "unsure": 0, "planted": 3, "caught": 3, "status": "ok"}
    assert len(asked) == 23 and all(model == judge.MODEL for _, _, model in asked)
    assert conn.execute("SELECT count(*) AS n FROM analytics.judge_verdicts").fetchone()["n"] == 23
    assert run(conn, agent) is None, "once a day"


def test_the_judge_is_not_told_which_results_are_planted(conn, monkeypatch):
    asked = answers(monkeypatch, good_judge)
    run(conn, ENRICHER)
    assert len({tuple(shown) for _, shown, _ in asked}) == 1 and "planted" not in str([shown for _, shown, _ in asked])


def test_many_wrong_results_are_reported_and_nothing_is_changed(conn, monkeypatch):
    before = conn.execute("SELECT md5(string_agg(c::text, '' ORDER BY company_id)) AS h FROM core.companies c").fetchone()["h"]
    answers(monkeypatch, lambda shown: {"verdict": "wrong", "reason": "the page is about another company"})
    assert run(conn, ENRICHER)["status"] == "low"
    text = judge.report(conn)
    assert "low" in text and "right 0%" in text and "another company" in text and "planted-" not in text
    assert conn.execute("SELECT md5(string_agg(c::text, '' ORDER BY company_id)) AS h FROM core.companies c").fetchone()["h"] == before
    assert conn.execute("SELECT count(*) AS n FROM core.enrichments").fetchone()["n"] == 30


def test_a_judge_that_always_says_yes_is_not_trusted(conn, monkeypatch):
    answers(monkeypatch, lambda shown: {"verdict": "right", "reason": "fine"})
    assert run(conn, SIGNALS)["status"] == "untrusted"


def test_an_answer_it_cannot_read_is_unsure(conn, monkeypatch):
    answers(monkeypatch, lambda shown: {"verdict": "Correct!"})
    out = run(conn, ENRICHER)
    assert out["unsure"] == 20 and out["status"] == "untrusted"


def test_few_results_say_nothing_about_the_agent(conn, monkeypatch):
    conn.execute("DELETE FROM analytics.fact_signal WHERE signal_id > (SELECT min(signal_id) + 3 FROM analytics.fact_signal)")
    answers(monkeypatch, good_judge)
    assert run(conn, SIGNALS)["status"] == "few"


def test_a_result_is_judged_once(conn, monkeypatch):
    answers(monkeypatch, good_judge)
    run(conn, ENRICHER)
    conn.execute("""INSERT INTO analytics.judge_runs SELECT day - 1, agent, model, judged, correct, wrong, unsure, planted, caught, status
                    FROM analytics.judge_runs""")
    conn.execute("UPDATE analytics.judge_verdicts SET day = day - 1")
    conn.execute("DELETE FROM analytics.judge_runs WHERE day = (SELECT max(day) FROM analytics.judge_runs)")       # as if it was yesterday
    first = {r["item"] for r in conn.execute("SELECT item FROM analytics.judge_verdicts WHERE item NOT LIKE 'planted%'")}
    run(conn, ENRICHER)
    day = conn.execute("SELECT max(day) AS d FROM analytics.judge_runs").fetchone()["d"]
    second = {r["item"] for r in conn.execute("SELECT item FROM analytics.judge_verdicts WHERE day = %s AND item NOT LIKE 'planted%%'", (day,))}
    assert len(first) == 20 and len(second) == 10 and not first & second


def test_when_the_model_does_not_answer_nothing_is_saved(conn, monkeypatch):
    def fails(shown):
        raise RuntimeError("the LLM is down")
    answers(monkeypatch, fails)
    with pytest.raises(RuntimeError):
        run(conn, ENRICHER)
    assert conn.execute("SELECT count(*) AS n FROM analytics.judge_runs").fetchone()["n"] == 0


def test_one_agent_that_fails_does_not_stop_the_other(conn, monkeypatch):
    from agents.judge import __main__ as command

    def half(shown):
        if "value" in shown:
            raise RuntimeError("the LLM is down")
        return good_judge(shown)
    answers(monkeypatch, half)
    monkeypatch.setattr(command, "connect", lambda: connect(DSN))
    monkeypatch.setenv("OPENROUTER_API_KEY", "x")
    asyncio.run(command.round_())
    assert [r["agent"] for r in conn.execute("SELECT agent FROM analytics.judge_runs")] == ["signals"]


def test_the_judge_must_be_another_model(monkeypatch):
    monkeypatch.setenv("ENRICHER_MODEL", judge.MODEL)
    with pytest.raises(ValueError, match="another model"):
        judge.check_model()


def test_the_gateway_knows_the_price_of_the_judge():
    from shared.llm_gateway import PRICES
    assert "meta.llama-3.3-70b-instruct" in PRICES
