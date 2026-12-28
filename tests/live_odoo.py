"""The whole Odoo connection against a real Odoo with the CRM app: connect, send, no duplicate, won, lost, wrong key.

    python -m tests.live_odoo <url> <database> <login> <API key>     needs JUSOOR_TEST_PG_DSN (an empty test database: it is wiped)

It makes three opportunities named 'Jusoor test ...' in that Odoo: use a test database."""

import asyncio
import os
import sys

from cryptography.fernet import Fernet

url, database, login, key = sys.argv[1:5]
DSN = os.environ["JUSOOR_TEST_PG_DSN"]
os.environ.update(CRM_SECRET_KEY=Fernet.generate_key().decode(), JUSOOR_ODOO_LOCAL="1", JUSOOR_PG_DSN=DSN)

from fastapi.testclient import TestClient  # noqa: E402

from api.main import app  # noqa: E402
from integrations.odoo import service, store  # noqa: E402
from shared.db.setup import connect, setup  # noqa: E402


def ok(condition, text):
    print(("ok   " if condition else "FAIL ") + text)
    if not condition:
        sys.exit(1)


conn = connect(DSN)
for schema in ("app", "work", "crawl", "staging", "core", "gold", "silver", "bronze", "analytics", "meta", "discovery"):
    conn.execute("DROP SCHEMA IF EXISTS " + schema + " CASCADE")
setup(conn)
web = TestClient(app)
account = {"email": "live@example.com", "password": "a long password"}
user_id = web.post("/auth/register", json=account).json()["user_id"]
me = {"Authorization": "Bearer " + web.post("/auth/login", json=account).json()["access_token"]}
ticket = conn.execute("INSERT INTO app.tickets (user_id, input, status) VALUES (%s, '{}', 'done') RETURNING ticket_id",
                      (user_id,)).fetchone()["ticket_id"]
offset = int.from_bytes(os.urandom(3)) * 100           # this Odoo may keep leads of an earlier run
conn.execute("SELECT setval('app.ticket_leads_lead_id_seq', %s)", (offset + 1,))
COMPANIES = [("Jusoor test مصنع النيل", "EG", "Cairo", "+20223456780", 82, "hot"), ("Jusoor test Riyadh Kitchens", "SA", "Riyadh", "+966112345670", 61, "warm"),
             ("Jusoor test <b>Dubai</b> Foods", "AE", "Dubai", "+97142345670", 40, "later")]
for name, country, city, phone, score, band in COMPANIES:
    company = conn.execute("""INSERT INTO core.companies (company_key, normalized_name, company_name, country, city, industry, phone, email, website,
                              description, address, data_level, outreach_readiness) VALUES (%s, %s, %s, %s, %s, 'Food Manufacturing', %s, 'info@test-company.com',
                              'https://test-company.com', 'Makes <i>food</i> for shops.', '1 Main St', 'gold', 'high') RETURNING company_id""",
                           (name, name, name, country, city, phone)).fetchone()["company_id"]
    conn.execute("""INSERT INTO app.ticket_leads (ticket_id, company_id, rank, fit_score, first_batch, state, need_score, band, reasons)
                    VALUES (%s, %s, 1, 0.5, true, 'scored', %s, %s, '{"breakdown": {"timing": 0}, "pitch_angle": "Fast delivery",
                    "reasons": [{"text": "Buys packaging", "source_url": "https://test-company.com/about"}], "risks": []}')""",
                 (ticket, company, score, band))


async def work():
    s = service.make_service(DSN)
    await s.drain()
    await service.sync(s)
    s.conn.close()


form = {"url": url, "api_key": key}
bad = web.put("/odoo", json={**form, "login": login, "api_key": "0123456789abcdef0123456789abcdef"}, headers=me)
ok(bad.status_code == 422, "a wrong API key: " + bad.json()["detail"])
bad = web.put("/odoo", json={**form, "database": "no_such_database", "login": login}, headers=me)
ok(bad.status_code == 422, "a wrong database: " + bad.json()["detail"])
good = web.put("/odoo", json=form, headers=me)
if good.json().get("need") == "login":
    ok(True, "asks for the login: " + good.json()["message"])
    good = web.put("/odoo", json={**form, "login": login}, headers=me)
else:
    ok(good.json()["connection"]["login"] == login, "the address and the key were enough")
ok(good.status_code == 200, "connected: " + str(good.json().get("detail") or "Odoo " + str(good.json()["connection"]["version"])))
ok(web.post("/odoo/leads", json={"ticket_id": str(ticket)}, headers=me).json() == {"queued": 3}, "three leads in the queue")
asyncio.run(work())
status = web.get("/odoo", headers=me).json()["connection"]
ok(status["leads"]["sent"] == 3 and status["error"] is None, "sent: " + str(status["leads"]) + " " + str(status["error"]))

odoo = store.client(conn, user_id)
odoo.connect()
sent = {r["lead_id"]: r["odoo_id"] for r in conn.execute("SELECT lead_id, odoo_id FROM app.odoo_leads ORDER BY lead_id")}
rows = odoo.search_read("crm.lead", [["id", "in", list(sent.values())]],
                        ["name", "partner_name", "phone", "email_from", "website", "city", "country_id", "priority", "type", "description", "tag_ids",
                         "stage_id", "user_id"], 10)
rows.sort(key=lambda r: r["id"])
ok([r["name"] for r in rows] == [c[0] for c in COMPANIES], "names, Arabic too: " + ", ".join(r["name"] for r in rows))
ok([r["priority"] for r in rows] == ["3", "2", "1"], "hot, warm and later became 3, 2 and 1 stars")
ok(all(r["country_id"] and r["tag_ids"] and r["type"] == "opportunity" and r["stage_id"] for r in rows),
   "country, tag and pipeline stage: " + str([r["country_id"][1] for r in rows]) + " " + str(rows[0]["stage_id"][1]))
ok(odoo.search_read("crm.lead", [["id", "=", rows[0]["id"]]], ["iap_enrich_done"])[0]["iap_enrich_done"], "Odoo's paid enrichment is not used on them")
ok("Fast delivery" in rows[0]["description"] and "test-company.com/about" in rows[0]["description"] and "<i>food" not in rows[0]["description"],
   "the notes hold the reasons with their sources, and web text is escaped")

conn.execute("UPDATE app.odoo_leads SET state = 'queued', odoo_id = NULL")         # a worker died after Odoo answered
conn.execute("UPDATE work.jobs SET state = 'queued', finished_at = NULL, attempts = 0 WHERE kind = 'odoo_send'")
asyncio.run(work())
again = {r["lead_id"]: r["odoo_id"] for r in conn.execute("SELECT lead_id, odoo_id FROM app.odoo_leads")}
ok(again == sent, "the same jobs again: the same three opportunities, no duplicate")

ids = list(sent.values())
odoo.call("crm.lead", "action_set_won", ids=[ids[0]])
odoo.call("crm.lead", "action_set_lost", ids=[ids[1]])
conn.execute("UPDATE app.odoo_connections SET synced_at = NULL")
asyncio.run(work())
back = conn.execute("SELECT l.outcome FROM app.lead_feedback l ORDER BY lead_id").fetchall()
ok([r["outcome"] for r in back] == ["deal", "not_interested"], "won and lost in Odoo came back as feedback for the scorer")
ok(web.get("/odoo", headers=me).json()["connection"]["leads"] == {"queued": 0, "sent": 3, "failed": 0, "won": 1, "lost": 1}, "the client's page shows it")
print("live odoo test passed: Odoo", odoo.version)
