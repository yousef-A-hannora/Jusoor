"""
Checks for the queue, the tickets and the services (ticket-worker, scorer, enricher, embedder) on a real Postgres.

    JUSOOR_TEST_PG_DSN=postgresql://jusoor:<password>@127.0.0.1:<port>/jusoor_test python -m tests.test_services

The test database is wiped and rebuilt; never point JUSOOR_TEST_PG_DSN at real data. No internet, no LLM and no
embedding model: websites, LLM answers and vectors are stand-ins. Embedding checks need the pgvector extension.
"""

import asyncio
import json
import os
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["OPENROUTER_API_KEY"] = ""          # no LLM; empty, because load_dotenv() fills in a missing one
os.environ.pop("JUSOOR_ENRICHER_APPROVED", None)
os.environ["EMBED_API_URL"] = "http://127.0.0.1:9"       # nobody answers there: tickets are matched by words

from agents.embedder import service as embedder  # noqa: E402
from agents.identifier import search  # noqa: E402
from agents.enricher import backlog, enricher, service as enricher_service  # noqa: E402
from agents.scorer import service as scorer_service  # noqa: E402
from api import auth  # noqa: E402
from shared import llm, mq, service as service_module, tickets  # noqa: E402
from shared.db.collector_repository import CollectorLeadRepository  # noqa: E402
from shared.db.setup import connect, setup  # noqa: E402
from shared.schemas.input_schemas import CompanyInput  # noqa: E402
from workflow import ticket_worker  # noqa: E402
from harness.collector import pipeline  # noqa: E402  (shared.config.use_collector)

FAIL = []


def check(cond, msg):
    print(("ok   " if cond else "FAIL ") + msg)
    if not cond:
        FAIL.append(msg)


# ====================================================================== without a database
print("\n-- enricher rules")
GOOD = """<html><head><title>Delta Boxes</title><meta name="description" content="Delta Boxes makes corrugated cartons and
printed packaging for food factories in Egypt and exports to the Gulf."></head><body><h1>Delta Boxes</h1>
<p>Our plant in Tenth of Ramadan makes corrugated cartons.</p></body></html>"""
PARKED = "<html><head><title>Domain for sale</title></head><body><p>Buy this domain today, best price.</p></body></html>"


def silver(**changes):
    return {"company_id": 7, "company_name": "Delta Boxes", "country": "EG", "city": None, "industry": "Plastics & Packaging",
            "description": None, "phone": "+20229999999", "email": None, "website": "https://deltaboxes.example",
            "domain": "deltaboxes.example", "address": None, "source_url": None, **changes}


def reader(html, **page):
    async def get_page(url):
        return {"status": 200, "url": url, "html": html, "error": "", "blocked": False, **page}
    return get_page


async def no_wait(limit):
    return None


def enrich(company, get_page):
    return asyncio.run(enricher.enrich(company, get_page, no_wait))


found = enrich(silver(), reader(GOOD))
check(found.result == "enriched" and "corrugated cartons" in found.values["description"][0], "description read from the website")
check(found.values["description"][1].startswith("https://deltaboxes.example"), "every value keeps its page")
check(enrich(silver(), reader(PARKED)).result == "ambiguous", "a parked domain is not the company")
check(enrich(silver(), reader("", status=403, blocked=True)).result == "blocked", "a blocked site is left alone")
check(enrich(silver(website=None, domain=None), reader(GOOD)).result == "not_found", "no website: waits for the search")
check(enrich(silver(domain="facebook.com"), reader(GOOD)).result == "not_found", "a social page is not a website")

real = llm.available, llm.ask_json
llm.available = lambda: True


async def invented(*args, **kwargs):
    return {"industry": "Chemicals", "industry_quote": "makes solvents and acids", "description": None}


async def proven(*args, **kwargs):
    return {"industry": enricher.INDUSTRIES[0], "industry_quote": "makes corrugated cartons", "description": None}

only_industry = silver(industry=None, description="Our plant makes corrugated cartons for food factories.")
llm.ask_json = invented
check("industry" not in enrich(only_industry, None).values, "an LLM value whose quote is not in the text is refused")
llm.ask_json = proven
check(enrich(only_industry, None).result == "enriched", "only the industry missing: chosen from our text, no website read")
llm.available, llm.ask_json = real

# ====================================================================== database
DSN = os.environ.get("JUSOOR_TEST_PG_DSN")
if not DSN:
    print("\nskip database checks (set JUSOOR_TEST_PG_DSN to an empty test database)")
    sys.exit(1 if FAIL else 0)

print("\n-- schema and queue")
conn = connect(DSN)
for schema in ("app", "work", "crawl", "staging", "core", "gold", "silver", "bronze", "analytics", "meta", "discovery"):
    conn.execute("DROP SCHEMA IF EXISTS " + schema + " CASCADE")
setup(conn)
VECTORS = setup(conn)
check(True, "schema created twice (safe to repeat)")

mq.put(conn, "score", 1)
mq.put(conn, "score", 1)
check(mq.counts(conn) == {"score": {"queued": 1}}, "the same job twice: one open job")
mq.put_many(conn, "score", [(i, i) for i in range(2, 301)])
taken, lock = [], threading.Lock()


def worker(name):
    own = connect(DSN)
    while True:
        job = mq.claim(own, ["score"], name)
        if job is None:
            break
        with lock:
            taken.append(job["key"])
        mq.finish(own, job)
    own.close()


threads = [threading.Thread(target=worker, args=("w%d" % i,)) for i in range(6)]
[t.start() for t in threads]
[t.join() for t in threads]
check(len(taken) == 300 and len(set(taken)) == 300, "6 workers, 300 jobs: each job done once")

mq.put(conn, "score", "a")
lost = mq.claim(conn, ["score"], "dead")
conn.execute("UPDATE work.jobs SET lease_until = now() - interval '1 second' WHERE job_id = %s", (lost["job_id"],))
again = mq.claim(conn, ["score"], "alive")
check(again and again["key"] == "a" and again["attempts"] == 2, "a dead worker's job goes to another one")
check(not mq.finish(conn, lost) and mq.finish(conn, again), "the late first worker cannot finish it any more")

mq.put(conn, "score", "b")
states = []
for _ in range(3):
    states.append(mq.retry(conn, mq.claim(conn, ["score"], "w"), "boom"))
    conn.execute("UPDATE work.jobs SET run_after = now()")
check(states == ["queued", "queued", "failed"], "three attempts, then failed")
mq.put(conn, "score", "c")
job = mq.claim(conn, ["score"], "w")
mq.defer(conn, job, 0, "cap")
check(mq.claim(conn, ["score"], "w")["attempts"] == 1, "a deferred job does not lose an attempt")

conn.execute("INSERT INTO work.limits (name, every, daily_max) VALUES ('t', interval '1 second', 2)")
waits = [mq.turn(conn, "t") for _ in range(3)]
check(waits[0] == 0 and 0.5 < waits[1] <= 1 and waits[2] is None, "shared pace: now, in a second, then the daily cap")
conn.execute("DELETE FROM work.jobs")


async def crash_after_save_test():
    async def handle(job, service):
        def save(c):
            c.execute("INSERT INTO work.limits (name, every) VALUES ('half', interval '1 second')")
            raise RuntimeError("the save broke half way")
        return save
    service = service_module.Service("t", {"score": handle}, dsn=DSN)
    await service.run_one()
    service.conn.close()

mq.put(conn, "score", "d")
asyncio.run(crash_after_save_test())
check(conn.execute("SELECT 1 FROM work.limits WHERE name = 'half'").fetchone() is None
      and mq.counts(conn) == {"score": {"queued": 1}}, "a save that breaks leaves nothing behind and the job comes back")
conn.execute("DELETE FROM work.jobs")

# ---------------------------------------------------------------------- pipeline
print("\n-- pipeline: levels, merge, duplicates")


def add(source="web_discovery", **record):
    pipeline.stage(conn, source, None, {"source_record_id": record["company_name"], "_url": record.get("website"), **record})


def row(name):
    return conn.execute("SELECT * FROM core.companies WHERE company_name = %s", (name,)).fetchall()


for i in range(6):
    add(company_name="Gulf Hotel %d" % i, country="KW", industry="Hospitality & Catering", phone="+9652222000%d" % i,
        website="https://gulfhotel%d.com" % i, description="A hotel in Kuwait with rooms, restaurants and a laundry.")
add(company_name="Delta Boxes", country="EG", city="Cairo", industry="Plastics & Packaging", phone="+20223456789")
add(company_name="Taken Trading", country="EG", city="Giza", industry="Building Materials", phone="+20223456700")
add(company_name="Taken Trading Co", country="EG", website="https://taken.example.com", industry="Building Materials",
    phone="+20223456711")
pipeline.process(conn)
hotels = conn.execute("SELECT count(*) AS n FROM core.companies WHERE data_level = 'gold'").fetchone()["n"]
check(hotels == 6 and mq.counts(conn) == {"embed": {"queued": 6}}, "every new gold company gets one embed job, silver none")

box = row("Delta Boxes")[0]
check(box["company_key"].startswith("n:") and box["data_level"] == "silver", "a company without a website has a name key")
record = {"company_name": "Delta Boxes", "country": "EG", "city": "Cairo", "website": "https://deltaboxes.com",
          "description": "Delta Boxes makes corrugated cartons for food factories in Egypt.", "_company_id": box["company_id"],
          "source_record_id": str(box["company_id"]), "source_url": "https://deltaboxes.com/"}
pipeline.stage(conn, enricher.SOURCE, None, record)
check(pipeline.process(conn) == {} and row("Delta Boxes")[0]["data_level"] == "silver",
      "not approved yet: the enricher's records wait in staging")
os.environ["JUSOOR_ENRICHER_APPROVED"] = "1"
pipeline.process(conn)
now = row("Delta Boxes")
check(len(now) == 1 and now[0]["company_id"] == box["company_id"] and now[0]["data_level"] == "gold"
      and now[0]["domain"] == "deltaboxes.com", "approved: same company, now with a website and gold")
add(company_name="Delta Boxes", country="EG", website="https://deltaboxes.com", industry="Plastics & Packaging",
    email="info@deltaboxes.com")
pipeline.process(conn)
check(len(row("Delta Boxes")) == 1 and row("Delta Boxes")[0]["email"] == "info@deltaboxes.com",
      "the collector finds the same website later: merged, no second company")

taken_id = row("Taken Trading")[0]["company_id"]
pipeline.stage(conn, enricher.SOURCE, None, {"company_name": "Taken Trading", "country": "EG", "_company_id": taken_id,
               "website": "https://taken.example.com", "source_url": "https://taken.example.com/", "source_record_id": "t"})
pipeline.process(conn)
check(row("Taken Trading")[0]["domain"] is None and conn.execute(
    "SELECT count(*) AS n FROM core.enrichments WHERE company_id = %s AND status = 'conflict'", (taken_id,)).fetchone()["n"] == 1,
      "a website that belongs to another company: a conflict for a person, never merged")

# ---------------------------------------------------------------------- tickets
print("\n-- a client's ticket, start to end")
user = auth.register(conn, "Client@Example.com", "correct horse")
check(user and auth.register(conn, "client@example.com", "other pass") is None, "one account per email")
token = auth.login(conn, "client@example.com", "correct horse")
check(token and auth.user_of(conn, token) == user, "login gives a token for this user")
check(auth.login(conn, "client@example.com", "wrong") is None and auth.user_of(conn, "nonsense") is None, "wrong password, wrong token")
check(conn.execute("SELECT 1 FROM app.sessions WHERE token_hash = %s", (token,)).fetchone() is None, "the token itself is not stored")
stranger = auth.register(conn, "other@example.com", "another pass")

BRIEF = (ROOT / "workflow" / "samples" / "client_description.txt").read_text(encoding="utf-8")


async def drain(*services):
    await asyncio.gather(*(service.drain() for service in services))
    for service in services:
        service.conn.close()


def work():
    asyncio.run(drain(ticket_worker.make_service(DSN)))


ticket = tickets.create(conn, user, CompanyInput(company_description=BRIEF), 50)
check(tickets.get(conn, ticket, user)["status"] == "queued", "opening a ticket only puts a job in the queue")
work()
view = tickets.get(conn, ticket, user)
check(view["status"] == "scoring" and view["profile"]["primary_domain"] == "Chemicals", "profiled and matched: scoring")
names = {x["company_name"] for x in conn.execute(
    "SELECT c.company_name FROM app.ticket_leads l JOIN core.companies c USING (company_id) WHERE l.ticket_id = %s", (ticket,))}
check(names == {"Gulf Hotel %d" % i for i in range(6)} | {"Delta Boxes"},
      "leads are the gold companies that fit (hotels, a factory): " + json.dumps(view["leads"]))
levels = conn.execute("""SELECT DISTINCT c.data_level FROM app.ticket_leads l JOIN core.companies c USING (company_id)""").fetchall()
check([x["data_level"] for x in levels] == ["gold"], "no silver or bronze lead")
check(tickets.get(conn, ticket, stranger) is None and tickets.leads(conn, ticket, stranger) == [], "another user sees nothing")
check(tickets.leads(conn, ticket, user) == [], "no unscored lead is shown")


async def scorers():
    await drain(*(scorer_service.make_service(DSN, slots=2) for _ in range(3)))

asyncio.run(scorers())
view = tickets.get(conn, ticket, user)
shown = tickets.leads(conn, ticket, user)
check(view["status"] == "done" and view["leads"]["scored"] == 7, "3 scorers at once: all scored, ticket done")
check(len(shown) == 7 and all(x["need_score"] is not None and x["source_urls"] for x in shown), "leads with score and sources")
check(all(sum(x["reasons"]["breakdown"].values()) >= 0 and x["reasons"]["why_now"] and x["reasons"]["pitch_angle"]
          for x in shown), "every lead says how its score is made, why now, and what to lead with")
check([x["need_score"] for x in shown] == sorted((x["need_score"] for x in shown), reverse=True), "best first")
check(tickets.feedback(conn, shown[0]["lead_id"], user, "meeting") and not tickets.feedback(conn, shown[0]["lead_id"], stranger, "deal"),
      "feedback from the owner only")
kept = conn.execute("SELECT * FROM analytics.scorer_outcomes").fetchall()
check(len(kept) == 1 and kept[0]["outcome"] == "meeting" and "product_fit" in kept[0]["feature_vector"],
      "feedback is kept with the score's breakdown, for the weights")

box_key = row("Delta Boxes")[0]["company_key"]
conn.execute("""INSERT INTO analytics.fact_signal (company_key, signal_type, country, evidence, evidence_url, source, published_date)
                VALUES (%s, 'expansion', 'EG', 'Delta Boxes opens a new factory', 'https://news.jusoor.com/1', 'test', current_date)""",
             (box_key,))
before = next(x for x in shown if x["company_name"] == "Delta Boxes")
conn.execute("UPDATE app.ticket_leads SET state = 'to_score' WHERE lead_id = %s", (before["lead_id"],))
mq.put(conn, "score", before["lead_id"])
asyncio.run(scorers())
after = next(x for x in tickets.leads(conn, ticket, user) if x["company_name"] == "Delta Boxes")
check(after["need_score"] > before["need_score"] and after["reasons"]["breakdown"]["timing"] > 0
      and "new factory" in after["reasons"]["why_now"], "a recent buying signal raises the score and is the reason to call now")

asked = []


async def fake_score(profile, leads, *, use_llm, rubric):
    asked.append(use_llm)
    return await real_agent_score(profile, leads, use_llm=False, rubric=rubric)

llm.available, scorer_service.LLM_LEADS = lambda: True, 2
one_scorer = scorer_service.make_service(DSN, slots=1)
agent = one_scorer.handlers["score"].__self__.agent
real_agent_score, agent.score = agent.score, fake_score
conn.execute("UPDATE app.ticket_leads SET state = 'to_score' WHERE ticket_id = %s", (ticket,))
mq.put_many(conn, "score", [(x["lead_id"], x["rank"]) for x in shown])
asyncio.run(drain(one_scorer))
check(sorted(asked) == [False] * 5 + [True] * 2, "the LLM reads only the first SCORER_LLM_LEADS leads")
llm.available = real[0]

os.environ["SCORE_LEADS"] = "3"
short = tickets.create(conn, user, CompanyInput(company_description=BRIEF))
work()
asyncio.run(scorers())
view = tickets.get(conn, short, user)
check(view["target_leads"] == 100 and view["leads"]["total"] == 7 and view["leads"]["scored"] == 3
      and view["leads"]["waiting"] == 0 and view["status"] == "done", "only the best SCORE_LEADS matches are scored, then the ticket is done")
check({x["rank"] for x in tickets.leads(conn, short, user)} == {1, 2, 3} and len(tickets.matches(conn, short, user)) == 7,
      "the scored ones are the identifier's best; the others stay in the matches")
del os.environ["SCORE_LEADS"]
tickets.cancel(conn, short, user)

print("\n-- questions, cancel, failures")
unclear = tickets.create(conn, user, CompanyInput(company_description="hello, we are a nice team"), 10)
work()
view = tickets.get(conn, unclear, user)
check(view["status"] == "needs_input" and view["questions"], "an unclear brief: the ticket waits with questions")
try:
    tickets.answer(conn, unclear, user, {"nonsense": "x"})
    check(False, "answers to other questions are refused")
except tickets.TicketError:
    check(True, "answers to other questions are refused")
replies = {"company_name": "Nice Pack", "primary_domain": "Plastics & Packaging", "offerings": "plastic bottles, boxes",
           "business_model": "manufacturer", "geography_served": "Kuwait", "country": "Kuwait"}
check(tickets.answer(conn, unclear, user, replies), "the client answers")
work()
check(tickets.get(conn, unclear, user)["status"] in ("scoring", "done"), "the profiler goes on from the saved session")

stopped = tickets.create(conn, user, CompanyInput(company_description=BRIEF), 10)
tickets.cancel(conn, stopped, user)
work()
check(tickets.get(conn, stopped, user)["status"] == "cancelled", "a cancelled ticket stays cancelled")

broken = tickets.create(conn, user, CompanyInput(company_description=BRIEF), 10)
work()
real_score = scorer_service.Scorer.score


async def bad_score(*args):
    raise RuntimeError("the LLM is down")

scorer_service.Scorer.score = bad_score
for _ in range(3):
    asyncio.run(scorers())
    conn.execute("UPDATE work.jobs SET run_after = now()")
scorer_service.Scorer.score = real_score
view = tickets.get(conn, broken, user)
check(view["status"] == "done" and view["leads"]["failed"] == view["leads"]["total"] > 0,
      "leads that cannot be scored do not keep the ticket open")

# ---------------------------------------------------------------------- background -> client
print("\n-- enricher, embedder and follow-up")
embedder.model.embed_companies = lambda texts, **options: [[0.1] * 768 for _ in texts]
asyncio.run(drain(embedder.make_service(DSN)))
work()
if VECTORS:
    n = conn.execute("SELECT count(*) AS n FROM core.company_embeddings").fetchone()["n"]
    check(n == 7 and embedder.fill_missing(DSN) == 0, "every gold company has a vector: " + str(n))
    search.embed_queries = lambda texts: [[0.1] * 768 for _ in texts]
    found = search.search(conn, ["hotels", "factories"], ["EG", "SA", "AE", "KW"], 5, lambda c: c["company_id"] == 1)
    ids = [company_id for company_id, similarity, buyer in found]
    check(len(ids) == len(set(ids)) == 5 and 1 not in ids and {b for *_, b in found} == {"hotels", "factories"},
          "search by meaning: no company twice, the excluded one left out, every buyer type in turn")
    repository = CollectorLeadRepository(DSN)
    plan = {"categories": ["hotels"], "ideal_buyer": "Hotels with a laundry.", "countries": ["kuwait"]}
    close = repository.search_by_meaning(plan, 20)
    check(len(close) == 6 and all(lead.country == "KW" and lead.source_urls and value > 0.9 for lead, value in close),
          "the same search for /leads/match and the command line")
    repository.close()
    check(search.search(conn, ["hotels"], ["QA"], 5) == [], "search by meaning keeps to the client's countries")
else:
    print("skip vectors (no pgvector in this Postgres)")
check(tickets.get(conn, ticket, user)["leads"]["total"] == 7, "companies that were gold before the ticket are not added again")

add(company_name="Sahara Hotel", country="KW", industry="Hospitality & Catering", phone="+96522220099", website="https://saharahotel.com")
pipeline.process(conn)
hotel = row("Sahara Hotel")[0]
check(hotel["data_level"] == "silver", "a silver hotel, not in any ticket")

HOTEL = """<html><head><title>Sahara Hotel</title><meta name="description" content="Sahara Hotel in Kuwait City has 120 rooms,
two restaurants and its own laundry for guests and events."></head><body><h1>Sahara Hotel</h1></body></html>"""
fetched = []


async def fake_fetch(client, url, **kwargs):
    fetched.append(url)
    return {"status": 200, "url": url, "html": HOTEL, "error": "", "blocked": False}

enricher_service.robots.allowed = lambda url: True
enricher_service.robots.crawl_delay = lambda url: None
enricher_service.fetcher.fetch = fake_fetch
mq.put(conn, "enrich", hotel["company_id"])
asyncio.run(drain(enricher_service.make_service(None, DSN, slots=3)))
check(fetched and conn.execute("SELECT result FROM core.enrichment_state WHERE company_id = %s",
                               (hotel["company_id"],)).fetchone()["result"] == "enriched", "the enricher read its website")
check(row("Sahara Hotel")[0]["data_level"] == "silver", "the enricher does not write to core.companies itself")
pipeline.process(conn)
check(row("Sahara Hotel")[0]["data_level"] == "gold", "the pipeline makes it gold")
asyncio.run(drain(embedder.make_service(DSN)))
work()
asyncio.run(scorers())
new = tickets.leads(conn, ticket, user, only_new=True)
check([x["company_name"] for x in new] == ["Sahara Hotel"] and new[0]["added_later"],
      "the finished ticket gets it as a new lead, scored")
check(tickets.get(conn, ticket, user)["status"] == "done", "the ticket stays done")

print("\n-- planner")
conn.execute("DELETE FROM work.jobs")
for i in range(20):
    add(company_name="Steel Works %d" % i, country="SA", industry="Metals & Steel", phone="+9661122200%02d" % i,
        website="https://steelworks%d.com" % i)
    add(company_name="Burger Place %d" % i, country="SA", industry="Restaurant", phone="+9661133300%02d" % i,
        website="https://burgerplace%d.com" % i)
pipeline.process(conn)
os.environ.pop("JUSOOR_ENRICHER_APPROVED")
backlog.TRIAL = 11                                   # one company was enriched above
check(backlog.top_up(conn) == 10 and backlog.top_up(conn) == 0, "before approval: never more than the trial")
os.environ["JUSOOR_ENRICHER_APPROVED"] = "1"
backlog.top_up(conn)
names = [x["company_name"] for x in conn.execute(
    """SELECT c.company_name FROM work.jobs j JOIN core.companies c ON c.company_id = j.key::int WHERE j.kind = 'enrich'""")]
check(sum(x.startswith("Steel") for x in names) == 20 and not any(x.startswith("Burger") for x in names),
      "B2B companies with a website are picked, restaurants are not")

removed = pipeline.reprocess_discovery(conn, "2000-01-01")
check(tickets.leads(conn, ticket, user, only_new=True) != [], "rebuilding discovery keeps companies that are in a ticket")

conn.close()
print("\n" + ("all service checks passed" if not FAIL else str(len(FAIL)) + " FAILED:\n  " + "\n  ".join(FAIL)))
sys.exit(1 if FAIL else 0)
