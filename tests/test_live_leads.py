"""Leads on request: 20 at a time, never one twice, a quota of leads, scored at once and sent to the open page one by one.

    JUSOOR_TEST_PG_DSN=... python -m pytest tests/test_live_leads.py       (an empty test database: it is wiped)"""

import asyncio

import os
import threading
import time

import pytest

DSN = os.environ.get("JUSOOR_TEST_PG_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="set JUSOOR_TEST_PG_DSN to an empty test database")
os.environ.update(OPENROUTER_API_KEY="", JUSOOR_AUTO_WORKERS="0", JUSOOR_AGENT_SPAWNER="0", EMBED_API_URL="http://127.0.0.1:9")

from fastapi.testclient import TestClient  # noqa: E402
from psycopg.types.json import Jsonb  # noqa: E402
from starlette.websockets import WebSocketDisconnect  # noqa: E402

from agents.scorer import service as scorer_service  # noqa: E402
from shared import mq, plans, search_health, tickets  # noqa: E402
from shared.db.setup import connect, setup  # noqa: E402
from workflow import ticket_worker  # noqa: E402

PROFILE = {"company_name": "Nile Soap", "primary_domain": "Chemicals", "business_model": "manufacturer", "confidence": 0.9, "country": "EG",
           "offerings": [{"name": "detergents", "kind": "product", "description": "laundry detergents", "category": "Chemicals"}],
           "target_buyer_segments": ["hotels"], "geography_served": ["Egypt"]}


@pytest.fixture
def conn(monkeypatch):
    monkeypatch.setenv("JUSOOR_PG_DSN", DSN)
    with connect(DSN) as conn:
        for schema in ("app", "work", "crawl", "staging", "core", "gold", "silver", "bronze", "analytics", "meta", "discovery"):
            conn.execute("DROP SCHEMA IF EXISTS " + schema + " CASCADE")
        setup(conn)
        conn.execute("""INSERT INTO core.companies (company_key, normalized_name, company_name, country, city, industry, description, phone,
                                                    data_level, outreach_readiness)
                        SELECT 'n:' || g, 'hotel ' || g, 'Hotel ' || g, 'EG', 'Cairo', 'Hospitality & Catering',
                               'A hotel with rooms, restaurants and its own laundry.', '+2022345' || lpad(g::text, 4, '0'), 'gold', 'high'
                        FROM generate_series(1, 70) g""")
        # the vector search is a stand-in: the best company is the one with the smallest ID
        def nearest(conn, client, plan, wanted, seen=()):
            rows = conn.execute("""SELECT company_id FROM core.companies WHERE data_level = 'gold' AND NOT (company_id = ANY(%s::int[]))
                                   ORDER BY company_id LIMIT %s""", (list(seen), wanted)).fetchall()
            return [(r["company_id"], 0.9, "hotels") for r in rows]
        monkeypatch.setattr(ticket_worker, "by_meaning", nearest)
        monkeypatch.setattr(ticket_worker.silver, "find_silver_backfill", lambda *a, **k: [])
        yield conn


@pytest.fixture
def web(conn):
    from api.main import app
    return TestClient(app)


def client(web, conn, email="a@b.co", profile=True):
    assert web.post("/auth/register", json={"email": email, "password": "password123"}).status_code == 201
    token = web.post("/auth/login", json={"email": email, "password": "password123"}).json()["access_token"]
    user = conn.execute("SELECT user_id FROM app.users WHERE email = %s", (email,)).fetchone()["user_id"]
    if profile:
        conn.execute("INSERT INTO app.profiles (user_id, version, profile) VALUES (%s, 1, %s)", (user, Jsonb(PROFILE)))
    return user, token, {"Authorization": "Bearer " + token}


def work(service):
    async def go():
        await service.drain()
        service.conn.close()
    asyncio.run(go())


def match():
    work(ticket_worker.make_service(DSN))


def score():
    work(scorer_service.make_service(DSN, slots=4))


def ids(conn, ticket):
    return [r["company_id"] for r in conn.execute("SELECT company_id FROM app.ticket_leads WHERE ticket_id = %s ORDER BY rank", (ticket,))]


def test_a_search_with_the_saved_profile_gives_the_best_20_and_all_go_to_the_scorer_at_once(conn, web):
    _, _, me = client(web, conn)
    answer = web.post("/tickets", json={}, headers=me)
    assert answer.status_code == 202 and answer.json()["status"] == "matching", answer.text
    ticket = answer.json()["ticket_id"]
    match()
    assert ids(conn, ticket) == list(range(1, 21))
    jobs = conn.execute("SELECT count(*) AS n, bool_and(run_after <= now()) AS now FROM work.jobs WHERE kind = 'score' AND state = 'queued'").fetchone()
    assert (jobs["n"], jobs["now"]) == (20, True)
    score()
    view = web.get(f"/tickets/{ticket}", headers=me).json()
    assert view["status"] == "done" and view["leads"]["scored"] == 20 and view["leads"]["batches"] == 1


def test_without_a_profile_the_client_is_asked_first(conn, web):
    _, _, me = client(web, conn, profile=False)
    assert web.post("/tickets", json={}, headers=me).status_code == 409


def test_more_gives_the_next_20_until_there_are_no_others(conn, web):
    _, _, me = client(web, conn)
    ticket = web.post("/tickets", json={}, headers=me).json()["ticket_id"]
    match(), score()
    sizes = []
    for _ in range(4):
        assert web.post(f"/tickets/{ticket}/more", headers=me).status_code == 202
        match(), score()
        sizes.append(len(ids(conn, ticket)))
    assert sizes == [40, 60, 70, 70] and ids(conn, ticket) == list(range(1, 71)), "no company twice"
    leads = web.get(f"/tickets/{ticket}/leads?limit=100", headers=me).json()["leads"]
    assert [x["batch"] for x in leads] == [1] * 20 + [2] * 20 + [3] * 20 + [4] * 10, "the first 20 stay on top"
    assert web.get(f"/tickets/{ticket}", headers=me).json()["status"] == "done"


def test_more_waits_for_the_batch_before_and_only_the_owner_asks(conn, web):
    _, _, me = client(web, conn)
    _, _, other = client(web, conn, "c@d.co")
    ticket = web.post("/tickets", json={}, headers=me).json()["ticket_id"]
    assert web.post(f"/tickets/{ticket}/more", headers=me).status_code == 409
    match(), score()
    assert web.post(f"/tickets/{ticket}/more", headers=other).status_code == 404
    assert [web.post(f"/tickets/{ticket}/more", headers=me).status_code for _ in range(2)] == [202, 409], "two clicks are one batch"


def test_a_new_search_gives_new_companies_and_another_client_starts_from_the_best(conn, web):
    _, _, me = client(web, conn)
    _, _, other = client(web, conn, "c@d.co")
    for _ in range(2):
        mine = web.post("/tickets", json={}, headers=me).json()["ticket_id"]
        match(), score()
    theirs = web.post("/tickets", json={}, headers=other).json()["ticket_id"]
    match()
    assert ids(conn, mine) == list(range(21, 41)) and ids(conn, theirs) == list(range(1, 21))


def test_a_new_client_has_200_leads_once(conn, web):
    user, _, me = client(web, conn)
    plan = web.get("/account/plan", headers=me).json()
    assert (plan["plan_tier"], plan["lead_limit"], plan["leads_used"], plan["leads_remaining"], plan["every_month"]) == ("free", 200, 0, 200, False)
    conn.execute("UPDATE app.user_plans SET lead_limit = 30 WHERE user_id = %s", (user,))
    ticket = web.post("/tickets", json={}, headers=me).json()["ticket_id"]
    match(), score()
    conn.execute("UPDATE app.ticket_leads SET created_at = now() - interval '3 months'")
    assert web.get("/account/plan", headers=me).json()["leads_remaining"] == 10, "the free leads do not come back every month"
    assert web.post(f"/tickets/{ticket}/more", headers=me).status_code == 202
    match(), score()
    assert len(ids(conn, ticket)) == 30, "only as many as are left"
    assert web.post(f"/tickets/{ticket}/more", headers=me).status_code == 402
    assert web.post("/tickets", json={}, headers=me).status_code == 402
    plans.set_plan(conn, "a@b.co", "starter")
    assert web.get("/account/plan", headers=me).json()["leads_remaining"] == 740, "a paid plan counts this month: 10 of these 30"


def test_a_lead_that_could_not_be_scored_is_not_counted(conn, web):
    _, _, me = client(web, conn)
    web.post("/tickets", json={}, headers=me)
    match()
    conn.execute("UPDATE app.ticket_leads SET state = 'failed' WHERE rank <= 5")
    score()
    assert web.get("/account/plan", headers=me).json()["leads_used"] == 15


def test_two_searches_at_once_share_no_company_and_not_more_than_the_quota(conn, web):
    user, _, me = client(web, conn)
    conn.execute("UPDATE app.user_plans SET lead_limit = 30 WHERE user_id = %s", (user,))
    for _ in range(2):
        assert web.post("/tickets", json={}, headers=me).status_code == 202

    threads = [threading.Thread(target=match) for _ in range(2)]
    [t.start() for t in threads], [t.join() for t in threads]
    got = [r["company_id"] for r in conn.execute("SELECT company_id FROM app.ticket_leads")]
    assert len(got) == len(set(got)) <= 30


def test_companies_that_waited_in_old_searches_are_not_scored_and_can_still_be_found(conn, web):
    user, _, me = client(web, conn)
    ticket = web.post("/tickets", json={}, headers=me).json()["ticket_id"]
    match(), score()
    old = conn.execute("""INSERT INTO app.ticket_leads (ticket_id, company_id, rank, fit_score, first_batch, state)
                          VALUES (%s, 21, 999, 0.3, FALSE, 'to_score') RETURNING lead_id""", (ticket,)).fetchone()["lead_id"]
    mq.put_many(conn, "score", [(old, 1)])
    score()
    row = conn.execute("SELECT state FROM app.ticket_leads WHERE lead_id = %s", (old,)).fetchone()
    assert row["state"] == "to_score" and web.get("/account/plan", headers=me).json()["leads_used"] == 20
    mq.put_many(conn, "score", [(old, 1)], wait_days=40)
    web.post(f"/tickets/{ticket}/more", headers=me)
    match(), score()
    assert conn.execute("SELECT state, rank FROM app.ticket_leads WHERE lead_id = %s", (old,)).fetchone() == {"state": "scored", "rank": 21}


def test_when_more_breaks_the_client_keeps_the_leads_and_can_ask_again(conn, web):
    _, _, me = client(web, conn)
    ticket = web.post("/tickets", json={}, headers=me).json()["ticket_id"]
    match(), score()
    web.post(f"/tickets/{ticket}/more", headers=me)
    with conn.transaction():
        tickets.fail(conn, ticket, "broken")
    assert web.get(f"/tickets/{ticket}", headers=me).json()["status"] == "done"
    conn.execute("DELETE FROM work.jobs")
    assert web.post(f"/tickets/{ticket}/more", headers=me).status_code == 202


def test_a_search_from_before_gives_20_too(conn, web):
    _, _, me = client(web, conn)
    ticket = web.post("/tickets", json={}, headers=me).json()["ticket_id"]
    match(), score()
    conn.execute("UPDATE app.tickets SET target_leads = 100")
    web.post(f"/tickets/{ticket}/more", headers=me)
    match()
    assert len(ids(conn, ticket)) == 40


def admin_login(web, conn, monkeypatch):
    from shared import admin
    monkeypatch.setenv("ADMIN_EMAIL", "boss@jusoor.test")
    monkeypatch.setenv("ADMIN_PASSWORD", "a-long-test-secret")
    admin.seed_admin(conn)
    token = web.post("/admin/login", json={"email": "boss@jusoor.test", "password": "a-long-test-secret"}).json()["access_token"]
    return {"Authorization": "Bearer " + token}


def test_an_admin_changes_the_batch_and_the_free_leads(conn, web, monkeypatch):
    _, _, me = client(web, conn)
    boss = admin_login(web, conn, monkeypatch)
    assert web.get("/admin/settings", headers=boss).json() == {"free_leads": 200, "lead_batch": 20}
    ticket = web.post("/tickets", json={}, headers=me).json()["ticket_id"]
    match(), score()
    answer = web.put("/admin/settings", json={"free_leads": 27, "lead_batch": 5}, headers=boss)
    assert answer.status_code == 200 and answer.json() == {"free_leads": 27, "lead_batch": 5}
    plan = web.get("/account/plan", headers=me).json()
    assert (plan["lead_limit"], plan["leads_remaining"], plan["batch_size"]) == (27, 7, 5), "also for clients from before"
    web.post(f"/tickets/{ticket}/more", headers=me)
    match(), score()
    assert len(ids(conn, ticket)) == 25, "the next batch of an old search has the new size"
    web.post("/tickets", json={}, headers=me)
    match(), score()
    assert web.get("/account/plan", headers=me).json()["leads_used"] == 27, "a new search gets the last two"
    assert web.put("/admin/settings", json={"free_leads": 30}, headers=boss).json() == {"free_leads": 30, "lead_batch": 5}, "one alone"
    assert web.get("/account/plan", headers=me).json()["leads_remaining"] == 3


def test_a_lower_quota_never_goes_below_zero_and_paid_plans_stay(conn, web, monkeypatch):
    _, _, me = client(web, conn)
    boss = admin_login(web, conn, monkeypatch)
    web.post("/tickets", json={}, headers=me)
    match(), score()
    web.put("/admin/settings", json={"free_leads": 0}, headers=boss)
    assert web.get("/account/plan", headers=me).json()["leads_remaining"] == 0
    assert web.post("/tickets", json={}, headers=me).status_code == 402
    plans.set_plan(conn, "a@b.co", "starter")
    assert web.get("/account/plan", headers=me).json()["lead_limit"] == 750


def test_only_an_admin_changes_settings_and_only_to_possible_numbers(conn, web, monkeypatch):
    _, _, me = client(web, conn)
    boss = admin_login(web, conn, monkeypatch)
    assert web.get("/admin/settings", headers=me).status_code == 403
    assert web.put("/admin/settings", json={"free_leads": 9999}, headers=me).status_code == 403
    for wrong in ({"lead_batch": 0}, {"lead_batch": 101}, {"free_leads": -1}, {"free_leads": 100001}, {"lead_batch": "x"}, {"other": 1}, {}):
        assert web.put("/admin/settings", json=wrong, headers=boss).status_code == 422, wrong
    assert web.get("/admin/settings", headers=boss).json() == {"free_leads": 200, "lead_batch": 20}


def test_a_new_gold_company_puts_no_work_in_the_queue(conn):
    from agents.embedder import service as embedder
    import inspect
    assert "follow_up" not in inspect.getsource(embedder) and not hasattr(tickets, "refresh_leads_for_company")


# ---------- the socket ----------
def hello(socket, token):
    socket.send_json({"token": token})
    return socket.receive_json()


def test_every_lead_comes_as_soon_as_it_is_scored(conn, web):
    _, token, me = client(web, conn)
    ticket = web.post("/tickets", json={}, headers=me).json()["ticket_id"]
    with web.websocket_connect(f"/tickets/{ticket}/live") as socket:
        assert hello(socket, token)["ticket"]["status"] == "matching"
        match()
        lead = conn.execute("SELECT min(lead_id) AS id FROM app.ticket_leads").fetchone()["id"]
        conn.execute("DELETE FROM work.jobs WHERE kind = 'score' AND key <> %s", (str(lead),))
        score()                                                                  # one of 20
        seen = []
        while not seen or seen[-1]["type"] != "lead":
            seen.append(socket.receive_json())
        assert seen[-1]["lead"]["lead_id"] == lead and seen[-1]["lead"]["need_score"] is not None and seen[-1]["lead"]["company_name"]
        assert conn.execute("SELECT count(*) AS n FROM app.ticket_leads WHERE state = 'to_score'").fetchone()["n"] == 19, "the others are not ready"
        mq.put_many(conn, "score", [(r["lead_id"], 1) for r in conn.execute("SELECT lead_id FROM app.ticket_leads WHERE state = 'to_score'")])
        score()
        leads, status = {lead}, None
        while status != "done":
            message = socket.receive_json()
            if message["type"] == "lead":
                leads.add(message["lead"]["lead_id"])
            elif message["type"] == "ticket":
                status = message["ticket"]["status"]
        assert len(leads) == 20, "all of them, then the end"


@pytest.mark.parametrize("who,code", [("nobody", 4401), ("stranger", 4404)])
def test_only_the_owner_listens(conn, web, who, code):
    _, token, me = client(web, conn)
    _, other, _ = client(web, conn, "c@d.co")
    ticket = web.post("/tickets", json={}, headers=me).json()["ticket_id"]
    with web.websocket_connect(f"/tickets/{ticket}/live") as socket:
        with pytest.raises(WebSocketDisconnect) as closed:
            hello(socket, {"nobody": "wrong", "stranger": other}[who])
        assert closed.value.code == code


def test_a_client_cannot_open_pages_without_end(conn, web, monkeypatch):
    from api import live
    monkeypatch.setattr(live, "PAGES", 1)
    _, token, me = client(web, conn)
    ticket = web.post("/tickets", json={}, headers=me).json()["ticket_id"]
    with web.websocket_connect(f"/tickets/{ticket}/live") as first:
        hello(first, token)
        with web.websocket_connect(f"/tickets/{ticket}/live") as second, pytest.raises(WebSocketDisconnect) as closed:
            hello(second, token)
        assert closed.value.code == 4429
    for _ in range(50):
        if not live.open_pages:
            break
        time.sleep(0.05)
    assert not live.open_pages and not live.hub.pages, "a closed page is forgotten"


def test_the_login_is_checked_while_the_page_is_open(conn, web, monkeypatch):
    from api import live
    monkeypatch.setattr(live, "PING", 0.2)
    _, token, me = client(web, conn)
    ticket = web.post("/tickets", json={}, headers=me).json()["ticket_id"]
    with web.websocket_connect(f"/tickets/{ticket}/live") as socket:
        hello(socket, token)
        assert socket.receive_json() == {"type": "ping"}
        conn.execute("DELETE FROM app.sessions")
        with pytest.raises(WebSocketDisconnect) as closed:
            for _ in range(20):
                socket.receive_json()
        assert closed.value.code == 4401


def test_a_waiting_client_never_waits_for_the_check_of_the_search(monkeypatch):
    search_health.forget()
    asked = threading.Event()

    def slow(base):
        asked.set()
        time.sleep(0.5)
        return "broken"
    monkeypatch.setattr(search_health, "_check", slow)
    start = time.monotonic()
    assert search_health.ready("http://x") is False and time.monotonic() - start < 0.2 and asked.wait(1)
    search_health.forget()


def test_after_a_lost_database_connection_the_page_reads_its_leads_again(conn, web):
    _, token, me = client(web, conn)
    ticket = web.post("/tickets", json={}, headers=me).json()["ticket_id"]
    with web.websocket_connect(f"/tickets/{ticket}/live") as socket:
        hello(socket, token)
        assert conn.execute("SELECT count(pg_terminate_backend(pid)) AS n FROM pg_stat_activity WHERE query LIKE 'LISTEN%' AND datname = current_database()").fetchone()["n"] == 1
        assert socket.receive_json() == {"type": "sync"}
        match()
        assert socket.receive_json()["type"] == "ticket", "and it listens again"


def test_the_matches_of_one_country(conn, web):
    _, _, me = client(web, conn)
    conn.execute("UPDATE core.companies SET country = 'KW' WHERE company_id <= 3")
    ticket = web.post("/tickets", json={}, headers=me).json()["ticket_id"]
    match()

    def ask(query=""):
        return web.get(f"/tickets/{ticket}/matches{query}", headers=me)
    assert len(ask().json()["matches"]) == 20
    kuwait = ask("?country=KW").json()
    assert [x["country"] for x in kuwait["matches"]] == ["KW"] * 3
    assert {x["name"]: x["total"] for x in kuwait["summary"]["country"]} == {"EG": 17, "KW": 3}, "the counts stay whole, for the menu"
    assert len(ask("?country=EG&limit=10&offset=10").json()["matches"]) == 7
    assert ask("?country=AE").json()["matches"] == [] and ask("?country=XX").status_code == 422
