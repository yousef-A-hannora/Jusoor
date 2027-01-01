"""The seven problems that had to be closed before the website is open to everybody (docs/FIXES.md, 1 to 7).

    JUSOOR_TEST_PG_DSN=... python -m tests.test_launch_blockers       (an empty test database: it is wiped)"""

import http.server
import os
import sys
import threading
from pathlib import Path

DSN = os.environ.get("JUSOOR_TEST_PG_DSN")
if not DSN:
    print("skip (set JUSOOR_TEST_PG_DSN to an empty test database)")
    sys.exit(0)
os.environ.update(JUSOOR_PG_DSN=DSN, JUSOOR_AUTO_WORKERS="0", OPENROUTER_API_KEY="", COMPLIANCE_API_KEY="")

import asyncio  # noqa: E402
import yaml  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware  # noqa: E402

from api import auth  # noqa: E402
from api.main import app  # noqa: E402
from shared import plans, tickets  # noqa: E402
from shared.db.setup import connect, setup  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
FAIL = []


def check(cond, msg):
    print(("ok   " if cond else "FAIL ") + msg)
    if not cond:
        FAIL.append(msg)


conn = connect(DSN)
for schema in ("app", "work", "crawl", "staging", "core", "gold", "silver", "bronze", "analytics", "meta", "discovery"):
    conn.execute("DROP SCHEMA IF EXISTS " + schema + " CASCADE")
setup(conn)
client = TestClient(app)


def account(email):
    assert client.post("/auth/register", json={"email": email, "password": "password123"}).status_code == 201
    token = client.post("/auth/login", json={"email": email, "password": "password123"}).json()["access_token"]
    return conn.execute("SELECT user_id FROM app.users WHERE email = %s", (email,)).fetchone()["user_id"], {
        "Authorization": "Bearer " + token}


def search(headers):
    return client.post("/tickets", json={"company": {"company_description": "We make cartons in Cairo"}}, headers=headers)


print("\n-- 1. every account has a plan")
user, headers = account("new@a.co")
plan = conn.execute("SELECT * FROM app.user_plans WHERE user_id = %s", (user,)).fetchone()
check(plan is not None and plan["plan_tier"] == "free" and plan["lead_limit"] is None, "a new account gets the free plan")
check(plans.get_plan_status(conn, user)["leads_remaining"] == 200, "200 leads")
conn.execute("UPDATE app.user_plans SET lead_limit = 0 WHERE user_id = %s", (user,))
check(search(headers).status_code == 402, "no leads left: the search is refused")
old = conn.execute("INSERT INTO app.users (email, password_hash) VALUES ('old@a.co', 'x') RETURNING user_id").fetchone()["user_id"]
check(plans.get_plan_status(conn, old)["plan_tier"] == "free", "an account from before the plans counts as free")
check(plans.check_quota_and_countries(conn, old)["plan_tier"] == "free", "and is limited like one")
plans.set_plan(conn, "old@a.co", "agency")
check(plans.get_plan_status(conn, old)["lead_limit"] == 20000, "a person can give an account another plan")

print("\n-- 2. no way around the plan")
check(client.post("/leads/match", json={}, headers=headers).status_code in (404, 405), "/leads/match is gone")
check(client.get("/metrics").status_code == 200, "Prometheus reads /metrics inside Docker")
check(client.get("/metrics", headers={"X-Forwarded-For": "203.0.113.9"}).status_code == 404, "from the internet (through Caddy) it is not there")

print("\n-- 3. leads the client got still count after a cancel")
user, headers = account("cancel@a.co")
ticket = search(headers).json()["ticket_id"]
ids = [conn.execute("""INSERT INTO core.companies (company_key, normalized_name, company_name, country, data_level, outreach_readiness)
                       VALUES (%s, %s, %s, 'EG', 'gold', 'high') RETURNING company_id""", (f"n:q{i}", f"q {i}", f"Q {i}")).fetchone()["company_id"] for i in range(4)]
conn.execute("UPDATE app.tickets SET status = 'scoring' WHERE ticket_id = %s", (ticket,))
with conn.transaction():
    tickets.add_leads(conn, ticket, [(i, 0.9, "fits", "gold", None) for i in ids])
check(plans.get_plan_status(conn, user)["leads_used"] == 4, "leads being scored are taken from the quota")
conn.execute("UPDATE app.ticket_leads SET state = 'scored', need_score = 50, band = 'warm' WHERE ticket_id = %s AND rank = 1", (ticket,))
assert client.post(f"/tickets/{ticket}/cancel", headers=headers).status_code == 200
check(plans.get_plan_status(conn, user)["leads_used"] == 1, "cancelled: the one the client saw counts, the others do not")

print("\n-- 4. only the compliance key hides a company")
ask = {"domain": "secret-firm.ae"}
check(client.post("/compliance/opt-out", json=ask, headers=headers).status_code in (401, 403), "no key on the server: a user cannot do it")
os.environ["COMPLIANCE_API_KEY"] = "the-key"
check(client.post("/compliance/opt-out", json=ask, headers=headers).status_code == 401, "a user cannot do it with the key set either")
check(client.post("/compliance/opt-out", json=ask, headers={"X-Compliance-Key": "the-key"}).status_code == 202, "the key can")

print("\n-- 5. no agent reads an address inside our network")
hits = []


class Inside(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        hits.append(self.path)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"SECRET")

    def log_message(self, *args):
        pass


server = http.server.HTTPServer(("127.0.0.1", 0), Inside)
threading.Thread(target=server.serve_forever, daemon=True).start()
inside = f"http://127.0.0.1:{server.server_port}"

from agents.enricher.tools.fetcher import PoliteFetcher  # noqa: E402
page = PoliteFetcher(site_delay_seconds=0).fetch(inside + "/enricher")
check(not page.text and not page.html, "the enricher gets nothing")

from shared.config import use_collector  # noqa: E402
use_collector()
from harness import robots  # noqa: E402
robots.allowed(inside + "/robots")

from agents.profiler import scraper  # noqa: E402
try:
    body = asyncio.run(scraper.AsyncFetcher.get(inside + "/profiler", timeout=5, retries=1)).body
except Exception:
    body = b""
check(b"SECRET" not in body, "the profiler gets nothing, even when a name changes its address after the check")
check(hits == [], f"no request reached the inside server: {hits}")

print("\n-- 6. containers: not root, no write access to the code, no .env")
dockerfile = (ROOT / "deploy/Dockerfile").read_text(encoding="utf-8")
for stage in dockerfile.split("\nFROM ")[1:]:
    users = [line.split()[1] for line in stage.splitlines() if line.startswith("USER ")]
    check(bool(users) and users[-1] not in ("root", "0"), "image " + stage.split("\n")[0].split(" AS ")[-1] + " ends as a normal user")
for name in ("docker-compose.yml", "deploy/docker-compose.yml"):
    services = yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))["services"]
    for service, given in services.items():
        if not str(given.get("image", "")).startswith("jusoor/") or service == "folders":
            continue
        code = [v for v in given["volumes"] if ":/srv/jusoor" in v]
        writable = [v for v in code if not v.endswith(":ro")]
        check(code and all("/data" in v for v in writable), f"{name} {service}: the code is read only")
        check(not any(v.split(":")[0] in (".", "..") for v in code), f"{name} {service}: the folder with .env is not mounted")
        check(given.get("cap_drop") == ["ALL"] and "no-new-privileges:true" in given.get("security_opt", []), f"{name} {service}: no extra rights")

print("\n-- 7. the visitor's address")
server_env = yaml.safe_load((ROOT / "deploy/docker-compose.yml").read_text(encoding="utf-8"))["services"]["api"]["environment"]
behind = TestClient(ProxyHeadersMiddleware(app, trusted_hosts=server_env["FORWARDED_ALLOW_IPS"]), client=("172.19.0.1", 5000))
conn.execute("DELETE FROM work.rate_hits")
codes = [behind.post("/auth/login", json={"email": f"u{i}@a.co", "password": "password123"},
                     headers={"X-Forwarded-For": f"10.9.8.{i}, 8.8.4.4" if i % 2 else f"1.2.3.{i}, 8.8.4.4"}).status_code for i in range(31)]
check(codes == [401] * 30 + [429], "an invented X-Forwarded-For does not make a new visitor")
check(TestClient(ProxyHeadersMiddleware(app, trusted_hosts=server_env["FORWARDED_ALLOW_IPS"]), client=("172.19.0.1", 5000)).post(
    "/auth/login", json={"email": "z@a.co", "password": "password123"}, headers={"X-Forwarded-For": "8.8.8.8"}).status_code == 401,
    "another visitor is not stopped")
check(conn.execute("SELECT count(*) AS n FROM work.rate_hits").fetchone()["n"] > 0, "the count is in the database: a restart does not empty it")
conn.execute("DELETE FROM work.rate_hits")
codes = [TestClient(app, client=(f"9.9.{i}.1", 1)).post("/auth/login", json={"email": "new@a.co", "password": "wrong-password"}).status_code
         for i in range(11)]
check(codes == [401] * 10 + [429], "ten wrong passwords for one account, also from different addresses")

if FAIL:
    print(f"\nFAILED ({len(FAIL)}):", *FAIL, sep="\n  ")
    sys.exit(1)
print("\ntest_launch_blockers: ok")
