"""Tests for admin seeding, login protection, 3 agent guidance modes, ON/OFF toggle, and resource auto-scaling.

    python -m tests.test_admin
    JUSOOR_TEST_PG_DSN=postgresql://... python -m tests.test_admin
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ["JUSOOR_AUTO_WORKERS"] = "0"
os.environ["JUSOOR_AGENT_SPAWNER"] = "0"
os.environ["OPENROUTER_API_KEY"] = ""

from shared import admin, agent_manager  # noqa: E402
from shared.config import use_collector  # noqa: E402

use_collector()
from harness.collector import discovery, frontier  # noqa: E402

FAIL: list[str] = []


def check(cond: bool, msg: str) -> None:
    print(("ok   " if cond else "FAIL ") + msg)
    if not cond:
        FAIL.append(msg)


# ====================================================================== 1. Pure unit checks (always run)
print("\n-- resource auto-scaling & instance configuration")
low_res = {"total_memory_mb": 2048, "available_memory_mb": 1100, "used_memory_percent": 46.0, "cpu_cores": 2, "cpu_percent": 20.0}
high_res = {"total_memory_mb": 16384, "available_memory_mb": 9000, "used_memory_percent": 45.0, "cpu_cores": 8, "cpu_percent": 25.0}
rec_low = admin.recommend_instances(low_res)
rec_high = admin.recommend_instances(high_res)
check(rec_low == {"collector": 1, "enricher": 1, "signal_collector": 1, "embedder": 1}, f"low resources -> 1 each: {rec_low}")
check(
    rec_high["collector"] == 2 and rec_high["enricher"] >= 3 and rec_high["signal_collector"] >= 2 and rec_high["embedder"] == 2,
    f"high resources scale up automatically: {rec_high}",
)

norm = admin.normalize_instances_config({"collector": "AUTO", "enricher": 3, "signal_collector": 99, "embedder": -2})
check(norm == {"collector": "auto", "enricher": 3, "signal_collector": 8, "embedder": 0}, f"instance config clamped & normalized: {norm}")

off_targets = admin.resolve_target_instances({"enabled": False, "instances": norm}, high_res)
check(all(v == 0 for v in off_targets.values()), "when master switch is OFF, all target instances resolve to 0")
on_targets = admin.resolve_target_instances({"enabled": True, "instances": norm}, high_res)
check(
    on_targets["collector"] == rec_high["collector"] and on_targets["enricher"] == 3 and on_targets["embedder"] == 0,
    f"when ON, 'auto' uses resource recommendation and manual numbers stay exact: {on_targets}",
)

cmd0, _, _ = agent_manager._agent_command("collector", 0)
cmd1, _, _ = agent_manager._agent_command("collector", 1)
check("--no-discover" not in cmd0 and "--no-discover" in cmd1, "extra collector instances pass --no-discover to avoid duplicate searches")

print("\n-- 3 guidance modes & category catalog")
check(len(admin.CATEGORY_CATALOG) == 30, f"all 30 categories available ({len(admin.CATEGORY_CATALOG)})")
sql_all, p_all = admin.scope_sql_filter("database_enrichment", None, None)
check(sql_all == "" and p_all == {}, "database_enrichment applies no restrictive filter")
sql_cc, p_cc = admin.scope_sql_filter("country_enrichment", "SA", None)
check("country = %(focus_country)s" in sql_cc and p_cc == {"focus_country": "SA"}, "country_enrichment filters by target country")
sql_cat, p_cat = admin.scope_sql_filter("category_enrichment", None, "food_manufacturing")
check(
    "focus_patterns" in p_cat and any("أغذية" in pat for pat in p_cat["focus_patterns"]) and any("food" in pat for pat in p_cat["focus_patterns"]),
    "category_enrichment builds bilingual AR + EN patterns",
)

print("\n-- FastAPI admin routes & static UI pages")
try:
    from fastapi.testclient import TestClient
    import api.main as api_main

    route_paths = set(api_main.app.openapi().get("paths", {}))
    expected_routes = {"/admin/login", "/admin/me", "/admin/dashboard", "/admin/agents/control", "/admin/agents/toggle"}
    check(expected_routes <= route_paths, f"all admin endpoints mounted in OpenAPI: {sorted(expected_routes & route_paths)}")

    static_client = TestClient(api_main.app)
    r_login_page = static_client.get("/admin-login.html")
    r_dash_page = static_client.get("/admin.html")
    check(r_login_page.status_code == 200 and "/admin/login" in r_login_page.text, "admin-login.html served cleanly")
    check(r_dash_page.status_code == 200 and "/admin/agents/control" in r_dash_page.text, "admin.html served cleanly")
    check(static_client.get("/admin/dashboard").status_code in (401, 403), "unauthenticated /admin/dashboard blocked")
except ModuleNotFoundError:
    print("skip FastAPI HTTP checks in collector-only venv")

# ====================================================================== 2. Database + API checks
DSN = os.environ.get("JUSOOR_TEST_PG_DSN")
if not DSN:
    print("\nskip database/API checks (set JUSOOR_TEST_PG_DSN to an empty test database)")
    sys.exit(1 if FAIL else 0)

os.environ["JUSOOR_PG_DSN"] = DSN
os.environ["ADMIN_EMAIL"] = "boss@jusoor.test"
os.environ["ADMIN_PASSWORD"] = "SuperSecret2026!"

from fastapi.testclient import TestClient  # noqa: E402

from agents.enricher import backlog  # noqa: E402
from agents.signal_collector import planner  # noqa: E402
from api.main import app  # noqa: E402
from harness.collector import control as collector_control  # noqa: E402
from shared.db.setup import connect, setup  # noqa: E402

conn = connect(DSN)
for schema in ("app", "work", "crawl", "staging", "core", "gold", "silver", "bronze", "analytics", "meta", "discovery"):
    conn.execute("DROP SCHEMA IF EXISTS " + schema + " CASCADE")
setup(conn)
seeded = admin.seed_admin(conn)
check(seeded["email"] == "boss@jusoor.test" and seeded["created"], "seeded admin account created from ADMIN_EMAIL/ADMIN_PASSWORD")

client = TestClient(app)

# No admin without the owner's own secret: this repository is public, so a password written in it is known to everybody
def admins():
    return {r["email"] for r in conn.execute("SELECT email FROM app.users WHERE is_admin")}


own = os.environ.pop("ADMIN_PASSWORD")
conn.execute("DELETE FROM app.users")
for given in (None, "JusoorAdmin2026!", "short-one"):
    os.environ.pop("ADMIN_PASSWORD", None)
    if given:
        os.environ["ADMIN_PASSWORD"] = given
    check(admin.seed_admin(conn)["email"] is None and admins() == set(), f"no admin account with ADMIN_PASSWORD={given!r}")
for taken in ("admin@jusoor.io", "boss@jusoor.test"):
    assert client.post("/auth/register", json={"email": taken, "password": "attacker123"}).status_code == 201
os.environ.pop("ADMIN_PASSWORD", None)
admin.seed_admin(conn)
check(admins() == set(), "an account that somebody registered with the admin's email does not become admin")
stolen = client.post("/auth/login", json={"email": "boss@jusoor.test", "password": "attacker123"}).json()["access_token"]
os.environ["ADMIN_PASSWORD"] = own
admin.seed_admin(conn)
check(admins() == {"boss@jusoor.test"}, "with the owner's secret the account is the admin")
check(client.post("/admin/login", json={"email": "boss@jusoor.test", "password": "attacker123"}).status_code == 401
      and client.get("/admin/dashboard", headers={"Authorization": "Bearer " + stolen}).status_code == 401,
      "whoever registered it before is out: another password, no open session")

# Regular client cannot log into admin panel
assert client.post("/auth/register", json={"email": "user@client.co", "password": "password123"}).status_code == 201
user_tok = client.post("/auth/login", json={"email": "user@client.co", "password": "password123"}).json()["access_token"]
check(
    client.post("/admin/login", json={"email": "user@client.co", "password": "password123"}).status_code == 403,
    "regular client account is rejected by /admin/login (403)",
)
check(
    client.get("/admin/dashboard", headers={"Authorization": f"Bearer {user_tok}"}).status_code == 403,
    "regular client bearer token is rejected by /admin/dashboard (403)",
)

# Seeded admin logs in and reads dashboard
login_res = client.post("/admin/login", json={"email": "boss@jusoor.test", "password": "SuperSecret2026!"})
check(login_res.status_code == 200 and "access_token" in login_res.json(), "seeded admin logs in via /admin/login")
admin_headers = {"Authorization": "Bearer " + login_res.json()["access_token"]}

dash = client.get("/admin/dashboard", headers=admin_headers)
check(dash.status_code == 200 and dash.json()["control"]["mode"] == "database_enrichment", "GET /admin/dashboard returns control & KPIs")

# Seed sample companies across countries & categories to verify agent guidance
conn.execute(
    """INSERT INTO core.companies (company_id, company_key, normalized_name, company_name, country, industry, website, domain, phone, description, outreach_readiness, data_level)
       VALUES
         (101, 'd:saudifood.sa|SA', 'saudifood', 'Saudi Food Factory', 'SA', 'Food Manufacturing', 'https://saudifood.sa', 'saudifood.sa', '+966112223333', NULL, 'medium', 'silver'),
         (102, 'd:egyptsteel.eg|EG', 'egyptsteel', 'Egypt Steel Works', 'EG', 'Metals & Steel', 'https://egyptsteel.eg', 'egyptsteel.eg', '+20223334444', NULL, 'medium', 'silver'),
         (103, 'd:saudipack.sa|SA', 'saudipack', 'Riyadh Dairy Co', 'SA', 'Food Manufacturing', 'https://riyadhdairy.sa', 'riyadhdairy.sa', '+966114445555', 'Produces fresh dairy and food products for hotels.', 'high', 'gold'),
         (104, 'd:cairochem.eg|EG', 'cairochem', 'Cairo Chemicals', 'EG', 'Chemicals', 'https://cairochem.eg', 'cairochem.eg', '+20225556666', 'Industrial chemicals and solvents manufacturer in Cairo.', 'high', 'gold')"""
)

# Switch to Country Enrichment (SA)
res_sa = client.put(
    "/admin/agents/control",
    headers=admin_headers,
    json={
        "enabled": True,
        "mode": "country_enrichment",
        "target_country": "SA",
        "instances": {"collector": 1, "enricher": 2, "signal_collector": "auto", "embedder": 1},
    },
)
check(res_sa.status_code == 200 and res_sa.json()["control"]["target_country"] == "SA", "switched to country_enrichment (SA)")
check(res_sa.json()["database"]["scoped_total"] == 2, "scoped database count reflects SA companies only (2 of 4)")

collector_control.invalidate()
q_countries = {q["country"] for _, q in zip(range(15), discovery.query_stream(conn, set()))}
check(q_countries == {"SA"}, f"collector discovery queries restricted to SA: {q_countries}")

conn.execute("DELETE FROM work.jobs")
backlog.top_up(conn)
enrich_keys = {r["key"] for r in conn.execute("SELECT key FROM work.jobs WHERE kind = 'enrich'").fetchall()}
check(enrich_keys == {"101"}, f"enricher backlog queued only SA silver company (101): {enrich_keys}")

planner.top_up(conn)
sig_keys = {r["key"] for r in conn.execute("SELECT key FROM work.jobs WHERE kind = 'signal_company'").fetchall()}
check(sig_keys == {"103"}, f"signal_collector queued only SA gold company (103): {sig_keys}")

# Switch to Category Enrichment (chemicals)
conn.execute("DELETE FROM work.jobs")
res_cat = client.put(
    "/admin/agents/control",
    headers=admin_headers,
    json={"enabled": True, "mode": "category_enrichment", "target_category": "chemicals"},
)
check(res_cat.status_code == 200 and res_cat.json()["control"]["target_category"] == "chemicals", "switched to category_enrichment (chemicals)")
collector_control.invalidate()
q_cats = {q["category"] for _, q in zip(range(15), discovery.query_stream(conn, set()))}
check(q_cats == {"chemicals"}, f"collector discovery queries restricted to chemicals: {q_cats}")
planner.top_up(conn)
sig_cat_keys = {r["key"] for r in conn.execute("SELECT key FROM work.jobs WHERE kind = 'signal_company'").fetchall()}
check(sig_cat_keys == {"104"}, f"signal_collector queued only chemicals gold company (104): {sig_cat_keys}")

# Turn master switch OFF
conn.execute("DELETE FROM work.jobs")
off_res = client.post("/admin/agents/toggle", headers=admin_headers, json={"enabled": False})
check(off_res.status_code == 200 and off_res.json()["control"]["enabled"] is False, "POST /admin/agents/toggle turns 24/7 agents OFF")
collector_control.invalidate()
site_id = frontier.add_site(conn, "chemtest.eg", "company_site", "active", "test", "EG", "chemicals")
frontier.enqueue(conn, site_id, "https://chemtest.eg/", "home")
check(frontier.claim(conn, False) is None, "collector claims nothing while master switch is OFF")
check(backlog.top_up(conn) == 0 and planner.top_up(conn) == 0, "enricher & signal_collector enqueue nothing while OFF")

conn.close()
print("\n" + ("FAILED: " + str(len(FAIL)) if FAIL else "all admin tests passed"))
sys.exit(1 if FAIL else 0)
