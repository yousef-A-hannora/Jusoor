"""The Odoo connection against a stand-in Odoo (a small local HTTP server that speaks both of its APIs). Run:

    python -m tests.test_odoo          the database part runs with JUSOOR_TEST_PG_DSN (an empty test database: it is wiped)

tests/live_odoo.py does the same against a real Odoo."""

import asyncio
import csv
import io
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from cryptography.fernet import Fernet

os.environ["CRM_SECRET_KEY"] = Fernet.generate_key().decode()

from integrations import csv_file  # noqa: E402
from integrations.odoo import client, mapping, secret, service, store  # noqa: E402
from integrations.odoo.client import NeedMore, Odoo, OdooError  # noqa: E402

KEY = "good-key-123456"
LEAD = {"lead_id": 7, "need_score": 81, "band": "hot", "company_name": "Nile <b>Steel</b>", "country": "EG", "city": "Cairo",
        "industry": "Metals & Steel", "description": "Steel <script>alert(1)</script> bars.", "phone": "+20223456780",
        "email": "info@nile.com", "website": "https://nile.com", "address": "1 Tahrir", "source_urls": ["https://nile.com/about", "javascript:x"],
        "decision_makers": [{"full_name": "Mona Adel", "job_title": "Owner", "email": None, "phone": None}],
        "reasons": {"reasons": [{"text": "Buys <i>coils</i>", "source_url": 'https://a.com/"x'}], "risks": ["Small"], "pitch_angle": "Price",
                    "why_now": "none", "breakdown": {"timing": 0}}}


class FakeOdoo(BaseHTTPRequestHandler):
    version, records, tags, fail_next, seen = 19, {}, {}, None, []
    databases = ["shop"]                             # None: the server does not list them

    def log_message(self, *args):
        pass

    def reply(self, data, status=200, headers=()):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def run(self, model, method, named):
        cls = type(self)
        if model == "res.users":
            return {"lang": "en_US", "uid": 2} if method == "context_get" else [{"id": 2, "login": "sales@shop.com"}]
        if model == "res.country":
            return [{"id": 65}]
        if method == "fields_get":
            return {"iap_enrich_done": {"type": "boolean"}}
        table = cls.tags if model == "crm.tag" else cls.records
        if method == "create":
            new = max(table, default=0) + 1
            table[new] = {"id": new, "active": True, "probability": 10.0, **named["vals_list"][0]}
            if cls.version >= 19:
                table[new]["won_status"] = "pending"
            return [new]
        out = list(table.values())
        for field, op, value in named["domain"]:
            out = [r for r in out if (r.get(field) in value if op == "in" else r.get(field) == value)]
        if not (named.get("context") or {}).get("active_test", True) is False:
            out = [r for r in out if r["active"]]
        return out[:named["limit"]]

    def do_POST(self):
        cls = type(self)
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/web/webclient/version_info":
            return self.reply({"result": {"server_version_info": [cls.version, 0, 0, "final", 0, ""]}})
        if self.path == "/web/database/list":
            return self.reply({"result": cls.databases} if cls.databases is not None else {"error": {"message": "Access Denied"}})
        cls.seen.append(self.path)
        if cls.fail_next:
            status, cls.fail_next = cls.fail_next, None
            if status == 302:
                return self.reply({}, 302, [("Location", "http://evil.example/")])
            self.send_response(status)
            self.send_header("Content-Length", "0")
            return self.end_headers()
        if self.path.startswith("/json/2/"):
            name = self.headers["X-Odoo-Database"]
            if name != "shop" and (name or cls.databases != ["shop"]):       # unknown, or not said and there are several
                self.send_response(404)
                self.send_header("Content-Length", "0")
                return self.end_headers()
            if self.headers["Authorization"] != "bearer " + KEY:
                return self.reply({"name": "werkzeug.exceptions.Unauthorized", "message": "Invalid apikey"}, 401)
            _, _, _, model, method = self.path.split("/")
            if model == "crm.lead" and method == "create" and "boom" in str(body):
                return self.reply({"name": "odoo.exceptions.ValidationError", "message": "Not allowed here"}, 422)
            return self.reply(self.run(model, method, body))
        params = body["params"]
        if params["method"] == "authenticate" and params["args"][0] != "shop":
            return self.reply({"error": {"message": "x", "data": {"name": "psycopg2.OperationalError", "message": 'database "x" does not exist'}}})
        if params["method"] == "authenticate":
            return self.reply({"result": 2 if params["args"][2] == KEY else False})
        _, uid, key, model, method, args, named = params["args"]
        assert uid == 2 and key == KEY
        if method == "create":                       # as the real Odoo 18: by position only
            assert "vals_list" not in named
            named = {"vals_list": args[0]}
        else:
            assert args == []
        self.reply({"result": self.run(model, method, named)})


server = HTTPServer(("127.0.0.1", 0), FakeOdoo)
threading.Thread(target=server.serve_forever, daemon=True).start()
URL = f"http://127.0.0.1:{server.server_port}"


def refused(action, words, retry=None):
    try:
        action()
    except OdooError as error:
        assert words in str(error), error
        assert retry is None or error.retry == retry
        assert KEY not in str(error)
        return
    raise AssertionError("should be refused: " + words)


def test_address():
    os.environ.pop("JUSOOR_ODOO_LOCAL", None)
    assert client.clean_url("shop.odoo.com/web#action=1") == "https://shop.odoo.com"
    refused(lambda: client.clean_url("http://shop.odoo.com"), "https")
    for bad in ("https://user:pass@shop.odoo.com", "ftp://x.com", "https://", "https://x.com:99999"):
        refused(lambda: client.clean_url(bad), "not a valid address")
    for inside in ("https://127.0.0.1", "https://10.0.0.5", "https://169.254.169.254", "https://localhost", "https://[::1]"):
        refused(lambda: Odoo(inside, KEY).connect(), "cannot be reached")
    os.environ["JUSOOR_ODOO_LOCAL"] = "1"


def test_calls():
    for version in (19, 18):
        FakeOdoo.version, FakeOdoo.records, FakeOdoo.tags, FakeOdoo.seen = version, {}, {}, []
        odoo = Odoo(URL, KEY, "shop", "sales@shop.com")
        assert odoo.connect() == version
        first = service.send(odoo, LEAD)
        assert FakeOdoo.records[first]["iap_enrich_done"] is True                    # no paid look-up from the client's credits
        assert service.send(odoo, LEAD) == first and len(FakeOdoo.records) == 1 and len(FakeOdoo.tags) == 1      # never twice
        FakeOdoo.records[first]["active"] = False
        assert service.send(odoo, LEAD) == first                                                                  # also when it was lost
        assert all(path.startswith("/json/2/") == (version == 19) for path in FakeOdoo.seen)
        refused(lambda: Odoo(URL, "bad-key-123456", "shop", "sales@shop.com").connect(), "refused", retry=False)
        FakeOdoo.fail_next = 503
        refused(lambda: odoo.search_read("crm.lead", [], ["id"]), "busy", retry=True)
        FakeOdoo.fail_next = 302
        refused(lambda: odoo.search_read("crm.lead", [], ["id"]), "redirects", retry=False)
    refused(lambda: Odoo("http://127.0.0.1:9", KEY).connect(), "does not answer", retry=True)


def asked(key=KEY, **given):
    """What the client must still tell: 'login', 'database' or nothing."""
    odoo = Odoo(URL, key, **given)
    try:
        odoo.connect()
    except NeedMore as more:
        return more.field
    assert (odoo.database or "shop", odoo.login) == ("shop", "sales@shop.com"), (odoo.database, odoo.login)
    return None


def test_two_fields():
    FakeOdoo.version, FakeOdoo.databases = 19, ["shop"]
    assert asked() is None                                            # the address and the key are enough
    FakeOdoo.databases = ["shop", "other"]
    assert asked() == "database" and asked(database="shop") is None
    FakeOdoo.version = 18
    assert asked() == "login" and asked(login="sales@shop.com") == "database"
    assert asked(login="sales@shop.com", database="shop") is None
    FakeOdoo.databases = ["shop"]
    assert asked(login="sales@shop.com") is None                      # its only database is found
    FakeOdoo.databases = None
    assert asked(login="sales@shop.com") == "database"
    for version in (18, 19):
        FakeOdoo.version, FakeOdoo.databases = version, ["shop"]
        refused(lambda: Odoo(URL, "bad-key-123456", login="sales@shop.com").connect(), "refused")
        refused(lambda: Odoo(URL, KEY, "wrong", "sales@shop.com").connect(), "no database with this name")
    odoo = Odoo("https://my-company.odoo.com", KEY)
    odoo._post = lambda *a, **k: (200, {"error": {}})
    assert odoo._databases() == ["my-company"]                        # Odoo Online: the first part of the address


def test_csv():
    text = csv_file.leads_csv([LEAD, {**LEAD, "company_name": '=HYPERLINK("http://x")', "phone": None, "band": "later", "reasons": None,
                                      "decision_makers": [], "city": "@cmd", "country": "SA"}])
    assert text.startswith("\ufeff")
    rows = list(csv.DictReader(io.StringIO(text[1:])))
    assert rows[0]["Phone"] == "+20223456780" and rows[0]["Country"] == "Egypt" and rows[0]["Priority"] == "Very High"
    assert rows[0]["Contact Name"] == "Mona Adel" and "81 / 100" in rows[0]["Notes"]
    assert rows[1]["Company Name"].startswith("'=") and rows[1]["City"] == "'@cmd" and rows[1]["Phone"] == ""      # never a formula


def test_mapping():
    values = mapping.opportunity(LEAD, 65, 3)
    assert values["priority"] == "3" and values["type"] == "opportunity" and values["country_id"] == 65 and values["tag_ids"] == [[4, 3]]
    assert values["contact_name"] == "Mona Adel" and values["referred"] == "Jusoor lead 7"
    text = values["description"]
    assert "<script>" not in text and "<i>" not in text and "javascript:" not in text and 'a.com/"x' not in text and "Why now" not in text
    small = mapping.opportunity({**LEAD, "phone": None, "email": None, "city": None, "reasons": None, "decision_makers": [], "band": "later"})
    assert "phone" not in small and "city" not in small and small["priority"] == "1"
    assert mapping.outcome({"won_status": "won", "active": True, "probability": 100}) == "deal"
    assert mapping.outcome({"won_status": "lost", "active": False, "probability": 0}) == "not_interested"
    assert mapping.outcome({"won_status": "pending", "active": True, "probability": 40}) is None
    assert mapping.outcome({"active": True, "probability": 100}) == "deal" and mapping.outcome({"active": False, "probability": 0}) == "not_interested"


def test_secret():
    data = secret.lock(KEY)
    assert KEY.encode() not in data and secret.unlock(data) == KEY
    old, os.environ["CRM_SECRET_KEY"] = os.environ["CRM_SECRET_KEY"], Fernet.generate_key().decode()
    try:
        secret.unlock(data)
        raise AssertionError("another key must not open it")
    except RuntimeError:
        pass
    os.environ["CRM_SECRET_KEY"] = old


def test_database(dsn):
    os.environ["JUSOOR_PG_DSN"] = dsn
    from fastapi.testclient import TestClient

    from api.main import app
    from shared.db.setup import connect, setup
    conn = connect(dsn)
    for schema in ("app", "work", "crawl", "staging", "core", "gold", "silver", "bronze", "analytics", "meta", "discovery"):
        conn.execute("DROP SCHEMA IF EXISTS " + schema + " CASCADE")
    setup(conn)
    setup(conn)
    web = TestClient(app)

    def user(email):
        account = {"email": email, "password": "a long password"}
        assert web.post("/auth/register", json=account).status_code == 201
        return {"Authorization": "Bearer " + web.post("/auth/login", json=account).json()["access_token"]}

    def ticket(email, companies):
        t = conn.execute("""INSERT INTO app.tickets (user_id, input, status) SELECT user_id, '{}', 'done' FROM app.users WHERE email = %s
                            RETURNING ticket_id""", (email,)).fetchone()["ticket_id"]
        return t, [conn.execute("""INSERT INTO app.ticket_leads (ticket_id, company_id, rank, fit_score, first_batch, state, need_score, band, reasons)
                                   VALUES (%s, %s, %s, 0.5, true, 'scored', %s, 'warm', '{"breakdown": {"timing": 0}}') RETURNING lead_id""",
                                (t, c, i, score)).fetchone()["lead_id"] for i, (c, score) in enumerate(companies, 1)]

    def company(name):
        return conn.execute("""INSERT INTO core.companies (company_key, normalized_name, company_name, country, industry, phone, data_level,
                               outreach_readiness) VALUES (%s, %s, %s, 'EG', 'Steel', '+20223456780', 'gold', 'medium') RETURNING company_id""",
                            (name, name, name)).fetchone()["company_id"]

    async def drain():
        s = service.make_service(dsn)
        await s.drain()
        await service.sync(s)
        s.conn.close()

    ann, bob = user("ann@a.com"), user("bob@b.com")
    ids = [company(n) for n in ("Alpha", "Beta", "boom")]
    first, leads = ticket("ann@a.com", [(ids[0], 80), (ids[1], 40)])
    FakeOdoo.version, FakeOdoo.records, FakeOdoo.tags = 19, {}, {}
    form = {"url": URL, "api_key": KEY}
    FakeOdoo.version, FakeOdoo.databases = 18, ["shop"]
    more = web.put("/odoo", json=form, headers=ann).json()
    assert more["need"] == "login" and "18" in more["message"] and more["connection"] is None, more
    FakeOdoo.version = 19
    assert web.get("/odoo").status_code in (401, 403)
    assert web.post("/odoo/leads", json={"ticket_id": str(first)}, headers=ann).status_code == 409
    wrong = web.put("/odoo", json={**form, "api_key": "bad-key-123456"}, headers=ann)
    assert wrong.status_code == 422 and "refused" in wrong.json()["detail"] and web.get("/odoo", headers=ann).json()["connection"] is None
    made = web.put("/odoo", json=form, headers=ann)
    assert made.status_code == 200 and KEY not in made.text and KEY not in web.get("/odoo", headers=ann).text
    assert KEY.encode() not in bytes(conn.execute("SELECT secret FROM app.odoo_connections").fetchone()["secret"])

    web.put("/odoo", json=form, headers=bob)
    assert web.post("/odoo/leads", json={"ticket_id": str(first)}, headers=bob).json() == {"queued": 0}, "another user's ticket"
    assert web.post("/odoo/leads", json={"ticket_id": str(first)}, headers=ann).json() == {"queued": 2}
    assert web.post("/odoo/leads", json={"ticket_id": str(first)}, headers=ann).json() == {"queued": 0}, "a second click"
    asyncio.run(drain())
    assert sorted(r["name"] for r in FakeOdoo.records.values()) == ["Alpha", "Beta"]
    shown = web.get(f"/tickets/{first}/leads", headers=ann).json()["leads"]
    assert [x["odoo"]["state"] for x in shown] == ["sent", "sent"]
    file = web.get(f"/tickets/{first}/leads.csv", headers=ann)
    assert file.status_code == 200 and "attachment" in file.headers["content-disposition"] and "Alpha" in file.text and "Beta" in file.text
    assert web.get(f"/tickets/{first}/leads.csv", headers=bob).status_code == 404 and web.get(f"/tickets/{first}/leads.csv").status_code in (401, 403)

    # another ticket finds Alpha again: not sent twice; the refused one is shown, and does not stop the others
    second, _ = ticket("ann@a.com", [(ids[0], 90), (ids[2], 70)])
    assert web.post("/odoo/leads", json={"ticket_id": str(second)}, headers=ann).json() == {"queued": 1}
    asyncio.run(drain())
    status = web.get("/odoo", headers=ann).json()["connection"]
    assert status["leads"] == {"queued": 0, "sent": 2, "failed": 1, "won": 0, "lost": 0}, status
    assert len(FakeOdoo.records) == 2

    # a competitor with score 0 is not sent with the others, only when the client chooses it
    fourth, zero = ticket("ann@a.com", [(company("Rival"), 0)])
    assert web.post("/odoo/leads", json={"ticket_id": str(fourth)}, headers=ann).json() == {"queued": 0}
    assert web.post("/odoo/leads", json={"ticket_id": str(fourth), "lead_ids": zero}, headers=ann).json() == {"queued": 1}
    asyncio.run(drain())
    assert "Rival" in {r["name"] for r in FakeOdoo.records.values()}

    # won in Odoo -> feedback for the scorer, once
    alpha = next(r for r in FakeOdoo.records.values() if r["name"] == "Alpha")
    alpha.update(won_status="won", probability=100)
    for _ in range(2):
        conn.execute("UPDATE app.odoo_connections SET synced_at = NULL")
        asyncio.run(drain())
    assert [r["outcome"] for r in conn.execute("SELECT outcome FROM app.lead_feedback")] == ["deal"]

    # auto send: only from the lowest score up
    third, small = ticket("ann@a.com", [(company("Gamma"), 60), (company("Delta"), 20)])
    assert web.patch("/odoo", json={"auto_send": True, "min_score": 50}, headers=ann).status_code == 200
    service.auto_send(conn)
    asyncio.run(drain())
    names = {r["name"] for r in FakeOdoo.records.values()}
    assert "Gamma" in names and "Delta" not in names

    # Odoo down: the job waits, nothing is lost and nothing fails
    web.patch("/odoo", json={"auto_send": False}, headers=ann)
    web.post("/odoo/leads", json={"ticket_id": str(third), "lead_ids": small}, headers=ann)
    FakeOdoo.fail_next = 503
    asyncio.run(drain())
    assert "Delta" not in {r["name"] for r in FakeOdoo.records.values()}
    conn.execute("UPDATE work.jobs SET run_after = now()")
    asyncio.run(drain())
    assert "Delta" in {r["name"] for r in FakeOdoo.records.values()}

    assert web.delete("/odoo", headers=ann).json() == {"disconnected": True}
    assert conn.execute("SELECT count(*) AS n FROM app.odoo_connections k JOIN app.users u USING (user_id) WHERE u.email = 'ann@a.com'").fetchone()["n"] == 0
    web.put("/odoo", json=form, headers=ann)
    assert web.post("/odoo/leads", json={"ticket_id": str(first)}, headers=ann).json() == {"queued": 0}, "connected again: still not twice"
    conn.close()


if __name__ == "__main__":
    for test in (test_address, test_calls, test_two_fields, test_csv, test_mapping, test_secret):
        test()
        print("ok  ", test.__name__)
    if os.environ.get("JUSOOR_TEST_PG_DSN"):
        test_database(os.environ["JUSOOR_TEST_PG_DSN"])
        print("ok   test_database")
    else:
        print("skip test_database (set JUSOOR_TEST_PG_DSN to an empty test database)")
    print("all odoo tests passed")
