"""
Checks for agents 1 (collector), 2 (profiler) and 3 (identifier) working together through workflow/run_workflow.py.

    python -m tests.test_workflow              offline parts + an empty test database (JUSOOR_TEST_PG_DSN)
    python -m tests.test_workflow --live       also the live collector database (JUSOOR_PG_DSN, read only)
                                               and one real website (profiler over the internet)

No LLM is used (the offline profiler and the identifier's deterministic matching), so the results are repeatable.
The test database is wiped and rebuilt with the collector's schema; never point JUSOOR_TEST_PG_DSN at real data.
"""

import asyncio
import json
import os
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["OPENROUTER_API_KEY"] = ""          # no LLM; empty, because load_dotenv() fills in a missing one

import psycopg  # noqa: E402

from workflow import feedback, inputs, run_workflow as w  # noqa: E402
from agents.identifier.matcher import LeadMatcherAgent  # noqa: E402
from agents.profiler.agent import CompanyProfilerAgent  # noqa: E402
from agents.profiler.offline import OfflineProfileExtractor, fold  # noqa: E402
from shared.config import COLLECTOR_DIR  # noqa: E402
from shared.schemas.input_schemas import CompanyInput, SourceDocument  # noqa: E402
from shared.schemas.lead_schemas import LeadMatchResponse  # noqa: E402
from shared.schemas.output_schemas import CompanyProfile  # noqa: E402

FAIL = []
LIVE = "--live" in sys.argv


def check(cond, msg):
    print(("ok   " if cond else "FAIL ") + msg)
    if not cond:
        FAIL.append(msg)


def run(coro):
    return asyncio.run(coro)


class NoScraper:
    """Stands in for the website scraper: offline checks never touch the internet."""

    def __init__(self, pages=None, error=None):
        self.pages, self.error = pages or [], error

    async def scrape(self, url):
        if self.error:
            raise self.error
        return self.pages, []


def profile_of(text=None, website=None, pages=None, answers=None):
    agent = CompanyProfilerAgent(scraper=NoScraper(pages), extractor=OfflineProfileExtractor())
    result = run(agent.start(CompanyInput(company_description=text, website_url=website)))
    if result.status == "needs_input" and answers:
        result = run(agent.resume(result.session, answers))
    return result


# ====================================================================== 2. profiler (offline, no network)
print("\n-- agent 2: profiler")
kw_text = (ROOT / "workflow" / "samples" / "client_description.txt").read_text(encoding="utf-8")
r = profile_of(kw_text)
p = r.profile
check(r.status == "completed", "Arabic text brief: profile completed without questions")
check(p and p.company_name == "الكويتية للمنظفات الصناعية", "company name read from 'اسم الشركة:'")
check(p and p.country == "Kuwait" and p.primary_domain == "Chemicals" and p.business_model == "manufacturer",
      "Kuwait / Chemicals / manufacturer")
check(p and {"hotels", "hospitals", "cleaning companies"} <= set(p.stated_customers),
      "buyers the client names (hotels, hospitals, cleaning companies) are kept as stated customers")
check(p and set(p.geography_served) >= {"Kuwait", "Saudi Arabia", "UAE"}, "export countries go to geography_served")
check(p and all(o.evidence for o in p.offerings), "every offering carries evidence from the client's text")
check(p and "Arabic" in p.languages and "English" in p.languages, "languages: Arabic and English")

r = profile_of("Company name: Cairo Pallets\nWe are a wooden pallets factory in Egypt. We supply contractors, "
               "exporters and furniture workshops with pine wood and plywood.")
check(r.profile and r.profile.business_model == "manufacturer",
      "'we supply contractors' does not make a pallet factory a contractor")
check(r.profile and r.profile.primary_domain == "Wood & Timber", "pallets / pine / plywood -> Wood & Timber")

r = profile_of("Company name: Nile Code\nWe build custom software, mobile apps and ERP systems for companies in Egypt "
               "and Saudi Arabia. Software development and IT outsourcing.")
check(r.profile and r.profile.business_model == "software", "software house -> software")

r = profile_of("Company name: Sparkle Dubai\nCleaning services company in Dubai: office cleaning, deep cleaning, "
               "facility maintenance services for hotels and malls in the UAE.")
check(r.profile and r.profile.country == "UAE" and r.profile.business_model == "service_provider",
      "cleaning services in Dubai -> UAE, service_provider")

r = profile_of("hello, we are a nice team")
check(r.status == "needs_input" and {q.field for q in r.questions} >= {"primary_domain", "offerings"},
      "a brief with no business in it: the profiler asks instead of guessing")

r = profile_of("Company name: Delta Steel\nSteel rebar and steel sheets trader.", answers=None)
check(r.status in ("completed", "needs_input"), "a brief with no country runs")
r2 = profile_of("Company name: Delta Steel\nSteel rebar and steel sheets trader.",
                answers={"geography_served": "Egypt, Kuwait"})
check(r2.status == "completed" and r2.profile.geography_served == ["Egypt", "Kuwait"],
      "the client's answer fills geography_served (resume)")

page = SourceDocument(url="https://www.example-cables.com.eg/", title="Home | Example Cables Egypt",
                      text="Example Cables manufactures power cables, transformers and switchgear in Cairo, Egypt.")
r = profile_of(website="https://www.example-cables.com.eg", pages=[page])
check(r.profile and r.profile.company_name == "Example Cables Egypt" and r.profile.country == "Egypt",
      "website only: name from the page title, country from .eg and the text")
check(r.profile and r.profile.primary_domain == "Electrical Equipment", "cables / transformers -> Electrical Equipment")

agent = CompanyProfilerAgent(scraper=NoScraper(error=RuntimeError("connection refused")),
                             extractor=OfflineProfileExtractor())
res = run(agent.start(CompanyInput(website_url="https://down.example.com",
                                   company_description="Company name: Down Co\nPlastic bottles factory in Riyadh.")))
check(res.profile is not None and any("scraping failed" in x.lower() for x in res.warnings),
      "website down: a warning, and the profile still comes from the description")

try:
    CompanyInput()
    check(False, "an empty client input is refused")
except Exception:
    check(True, "an empty client input is refused")

# leads count: default and limit 1000 (API schema and workflow command)
from shared.schemas.lead_schemas import LeadMatchRequest  # noqa: E402
field = LeadMatchRequest.model_fields["total_leads"]
check(field.default == 1000 and any(getattr(m, "le", None) == 1000 for m in field.metadata),
      "API: total_leads defaults to 1000, at most 1000")
try:
    run(w.main(["--text", "x", "--leads", "1001"]))
    check(False, "workflow refuses --leads 1001")
except SystemExit as stop:
    check(stop.code == 2, "workflow refuses --leads 1001")

# CSV input
csv_args = types.SimpleNamespace(website=None, text=None, csv=str(ROOT / "workflow" / "samples" / "clients.csv"))
rows = list(inputs.inputs_from_args(csv_args))
check(len(rows) == 2 and rows[0][0] == "Delta Pallets & Timber", "CSV: two clients read, labelled by name")
check(rows[0][1].products_services[:2] == ["pine wood", "beech wood"], "CSV: products split on ';'")
check("Company name: Delta Pallets & Timber" in rows[0][1].company_description, "CSV: name passed to the profiler")
tmp = Path(tempfile.mkdtemp(prefix="jusoor_wf_test_"))
(tmp / "odd.csv").write_text("Company_Name ,Website,Description,Products_Services\n,,,\n,,,bolts; nuts\n"
                             "Acme Labs,acme-labs.com,Lab equipment supplier,\n", encoding="utf-8-sig")
rows = list(inputs.inputs_from_args(types.SimpleNamespace(website=None, text=None, csv=str(tmp / "odd.csv"))))
check(len(rows) == 2, "CSV: a fully empty row is skipped")
check(rows[0][1] is None and rows[0][0] == "CSV line 3" and "website, description" in rows[0][2],
      "CSV: a row with only products is reported (line number + reason), not a crash")
check(rows[1][1] is not None and rows[1][1].website_url == "acme-labs.com",
      "CSV with spaced headers and a BOM: read (the scraper adds https:// itself)")
from agents.profiler.scraper import ScraplingWebsiteScraper  # noqa: E402
check(ScraplingWebsiteScraper.normalize_url("acme-labs.com").startswith("https://acme-labs.com"),
      "a website without https:// is normalised by the profiler's scraper")

# ====================================================================== 3 + 1. identifier on the collector schema
DSN = os.environ.get("JUSOOR_TEST_PG_DSN")
if not DSN:
    print("\nskip database checks (set JUSOOR_TEST_PG_DSN to an empty test database)")
else:
    print("\n-- agents 1 + 3: identifier on the collector's database (test copy)")
    sys.path.insert(1, str(COLLECTOR_DIR))
    from harness.collector import db, discovery  # noqa: E402

    conn = db.connect(DSN)
    for schema in ("app", "work", "crawl", "staging", "core", "gold", "silver", "bronze", "analytics", "meta", "discovery"):
        conn.execute("DROP SCHEMA IF EXISTS " + schema + " CASCADE")
    db.init_schema(conn)

    def company(key, name, country, industry, level, phone=None, email=None, desc=None, domain=None):
        conn.execute("""INSERT INTO core.companies (company_key, normalized_name, company_name, country, industry, phone,
                        email, description, domain, website, outreach_readiness, data_level)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'medium', %s)""",
                     (key, name.lower().replace(" ", ""), name, country, industry, phone, email, desc, domain,
                      "https://" + domain if domain else None, level))
        conn.execute("""INSERT INTO analytics.company_sources (company_key, source, source_record_id, source_url)
                        VALUES (%s, 'web_discovery', %s, %s)""", (key, key, "https://" + (domain or "x.example") + "/"))

    for i in range(8):
        company("g%d" % i, "Gulf Hotel %d" % i, "KW" if i < 5 else "AE", "Hospitality & Catering", "gold",
                "+9652222000%d" % i, "info@hotel%d.com" % i, "A hotel with rooms, restaurants and events.",
                "gulfhotel%d.com" % i)
    for i in range(3):
        company("c%d" % i, "Kuwait Detergents Rival %d" % i, "KW", "Chemicals", "gold", "+9652333000%d" % i,
                "sales@rival%d.com" % i, "Detergents and disinfectants factory.", "rival%d.com" % i)
    for i in range(4):
        company("s%d" % i, "City Hospital %d" % i, "KW", "Hospitals", "silver", "+9652444000%d" % i,
                domain="cityhospital%d.com" % i)
    for i in range(2):
        company("b%d" % i, "Shine Cleaning Company %d" % i, "SA", "cleaning companies", "bronze",
                domain="shine%d.com" % i)
    company("self", "الكويتية للمنظفات الصناعية", "KW", "Chemicals", "gold", "+96524440999",
            "info@self.com", "Detergents factory in Kuwait.", "self-detergents.com")
    company("far", "Riverside Hotel", "EG", "Hospitality & Catering", "gold", "+20223330000", "a@riverside.com",
            "Hotel in Cairo with restaurants.", "riverside.com")

    repo = w.CollectorLeadRepository(DSN)
    counts = repo.count_by_tier()
    check(counts == {"golden": 13, "silver": 4, "bronze": 2}, "lead pool counted per level: " + json.dumps(counts))

    probe = repo._conn.execute("SELECT company_key, (1) AS kw_hits FROM gold.companies ORDER BY "
                               "(CASE WHEN kw_hits >= 1 THEN 1 ELSE 0 END) DESC LIMIT %s".replace("%s", "?"), [3])
    check(len(probe.fetchall()) == 3, "Postgres adapter: DuckDB-style ORDER BY on a select alias runs")

    cands = repo.search_candidates(tier="golden", keywords={"hotels", "hotel"}, countries={"kuwait"},
                                   home_country="Kuwait", exclude_company_name="الكويتية للمنظفات الصناعية",
                                   limit=20, priority_keywords=["hotel"], business_model="manufacturer")
    check(cands and all("Hotel" in c.company_name for c in cands), "keyword search finds the hotels")
    check(cands and cands[0].country == "KW", "home country ranked first")
    check(cands and all(c.source_urls for c in cands), "every candidate keeps its collector source_url")
    check(cands and all(c.tier == "golden" for c in cands), "tier matches the level view")

    for person, title, group in (("Sara Fahad", "General Manager", "executive"), ("Omar Saleh", "Purchasing Manager", "procurement")):
        conn.execute("""INSERT INTO core.decision_makers (company_key, name_key, full_name, job_title, role_group, source, source_url)
                        SELECT company_key, %s, %s, %s, %s, 'web_discovery', 'https://x.example/team' FROM core.companies""",
                     (person.lower().replace(" ", ""), person, title, group))
    p = profile_of(kw_text).profile
    matcher = LeadMatcherAgent(repository=repo, api_key="")
    resp = run(matcher.match(p, total_leads=8, use_llm=False))
    names = [lead.company_name for lead in resp.leads]
    check(resp.total_returned == len(resp.leads) <= 8, "returns at most the number asked for")
    check(p.company_name not in names, "the client itself is never one of its leads")
    check(len(set(lead.id for lead in resp.leads)) == len(resp.leads), "no lead twice")
    check(sum(resp.tier_breakdown.values()) == resp.total_returned, "tier breakdown adds up")
    in_db = {r["company_key"]: r["data_level"] for r in conn.execute("SELECT company_key, data_level FROM core.companies")}
    tier_level = {"golden": "gold", "silver": "silver", "bronze": "bronze"}
    check(all(in_db.get(lead.id) == tier_level[lead.tier] for lead in resp.leads),
          "every lead is a real company in the collector's database, at its real level")
    check(all(lead.explanation for lead in resp.leads), "every lead has an explanation")
    check(resp.leads and all([d.full_name for d in lead.decision_makers] == ["Omar Saleh", "Sara Fahad"]
                             and lead.decision_makers[0].source_url for lead in resp.leads),
          "every lead carries its decision makers with their source, procurement first")
    check(all(isinstance(lead.fields_for_agent3, list) for lead in resp.leads), "missing fields listed for agent 4")
    silver_leads = [lead for lead in resp.leads if lead.tier == "silver"]
    check(all("email" in lead.fields_for_agent3 for lead in silver_leads), "a lead with no email lists 'email' as missing")

    big = run(matcher.match(p, total_leads=40, use_llm=False))
    check(big.total_returned <= 18, "asking for more leads than exist returns what exists (no padding)")

    # whole workflow step (profile -> identifier -> files), offline
    w.OUT_DIR = tmp / "out"
    args = types.SimpleNamespace(leads=8, offline=True, no_feed_collector=True, dsn=DSN)
    summary = run(w.run_one("brief", CompanyInput(company_description=kw_text), args, repo, lambda m: None))
    folder = Path(summary["folder"])
    check(summary["status"] == "completed" and (folder / "profile.json").exists() and (folder / "leads.json").exists()
          and (folder / "summary.md").exists(), "workflow writes profile.json, leads.json and summary.md")
    prof = CompanyProfile.model_validate_json((folder / "profile.json").read_text(encoding="utf-8"))
    leads = LeadMatchResponse.model_validate_json((folder / "leads.json").read_text(encoding="utf-8"))
    check(prof.company_name == p.company_name, "profile.json validates against the profiler's schema")
    check(leads.total_returned == len(leads.leads), "leads.json validates against the identifier's schema")
    check(all(fold_cat != "chemicals" for fold_cat in (fold(lead.category) for lead in leads.leads)),
          "offline: companies in the client's own category (competitors) are left out")
    check(not any("Rival" in lead.company_name for lead in big.leads),
          "competitors score below the lowest fit: not returned even when there is room")
    check(big.leads and all(lead.tier == "golden" for lead in big.leads), "leads come from gold only")
    every = run(LeadMatcherAgent(repository=repo, api_key="", tiers=LeadMatcherAgent.ALL_TIERS).match(p, 40, use_llm=False))
    check({lead.tier for lead in every.leads} >= {"golden", "silver"}, "tiers=ALL_TIERS still searches the other levels")
    check(summary["company_name"] in (folder / "summary.md").read_text(encoding="utf-8"), "summary.md names the client")
    check("Omar Saleh (Purchasing Manager)" in (folder / "summary.md").read_text(encoding="utf-8"), "summary.md shows who to contact")

    nothing = run(w.run_one("empty", CompanyInput(company_description="hello there"), args, repo, lambda m: None))
    check(nothing["status"] == "needs_input" and nothing["questions"],
          "a client the profiler cannot understand stops with its questions, no leads invented")

    # agent 1 feedback: too few leads -> new sites queued for the collector
    print("\n-- agent 1: collector feedback")
    real_up, real_search = discovery.searxng_up, discovery.searxng_search
    calls = []

    def fake_search(query, page=1, base=None, term=None):
        calls.append(query)
        return ["https://www.newhotel-kw.com/about", "https://gulfhotel0.com/", "https://www.facebook.com/x"], None

    discovery.searxng_up, discovery.searxng_search = (lambda base=None: True), fake_search
    feedback.time.sleep = lambda s: None
    try:
        fb = feedback.feed_collector(DSN, p, types.SimpleNamespace(total_returned=2), 20, lambda m: None)
        check(fb["new_sites_queued"] == 1, "a new company site is queued; a known company and a social page are not")
        site = conn.execute("SELECT status, origin FROM crawl.sites WHERE domain = 'newhotel-kw.com'").fetchone()
        check(site and site["origin"] == "workflow" and site["status"] == "active",
              "queued site is in the collector's frontier, marked origin=workflow")
        queued = conn.execute("""SELECT count(*) AS n FROM crawl.frontier f JOIN crawl.sites s USING (site_id)
                                 WHERE s.domain = 'newhotel-kw.com'""").fetchone()["n"]
        check(queued == 1, "its home page is waiting in the crawl queue")
        check(calls and all(q.isascii() and q.endswith("Kuwait") for q in calls),
              "searches are buyer category + the client's country")
        again = feedback.feed_collector(DSN, p, types.SimpleNamespace(total_returned=2), 20, lambda m: None)
        check(again["new_sites_queued"] == 0, "running it again queues nothing twice")
        logged = conn.execute("SELECT count(*) AS n FROM discovery.queries WHERE engine = 'searxng'").fetchone()["n"]
        check(logged == len(set(calls)), "every search is logged in discovery.queries")
        discovery.searxng_up = lambda base=None: False
        down = feedback.feed_collector(DSN, p, types.SimpleNamespace(total_returned=2), 20, lambda m: None)
        check("skipped" in down, "SearXNG down: the feedback step is skipped, nothing breaks")
    finally:
        discovery.searxng_up, discovery.searxng_search = real_up, real_search

    args = types.SimpleNamespace(leads=40, offline=True, no_feed_collector=False, dsn=DSN)
    discovery.searxng_up = lambda base=None: False
    try:
        s2 = run(w.run_one("brief", CompanyInput(company_description=kw_text), args, repo, lambda m: None))
    finally:
        discovery.searxng_up = real_up
    check(s2["collector_feedback"] is not None, "workflow calls the collector when leads are short")

    repo.close()
    conn.close()

# ====================================================================== live: real database + real website
if LIVE:
    print("\n-- live: collector database (read only) + a real website")
    live_dsn = os.environ.get("JUSOOR_PG_DSN")
    if not live_dsn:
        check(False, "--live needs JUSOOR_PG_DSN")
    else:
        repo = w.CollectorLeadRepository(live_dsn)
        counts = repo.count_by_tier()
        check(sum(counts.values()) > 1_000_000, "live lead pool: " + json.dumps(counts))
        try:
            repo._pg.execute("CREATE TEMP TABLE should_fail (x int)")
            repo._pg.execute("INSERT INTO should_fail VALUES (1)")
            wrote = True
        except Exception:
            wrote = False
        check(not wrote, "the identifier's connection is read only")
        w.OUT_DIR = Path(tempfile.mkdtemp(prefix="jusoor_wf_live_"))
        args = types.SimpleNamespace(leads=20, offline=True, no_feed_collector=True, dsn=live_dsn)
        s = run(w.run_one("https://www.elsewedyelectric.com", CompanyInput(website_url="https://www.elsewedyelectric.com"),
                          args, repo, print))
        check(s["status"] == "completed" and s["leads"] == 20, "live website client: 20 leads")
        check(s["primary_domain"] == "Electrical Equipment" and s["country"] == "Egypt",
              "live website profiled as Electrical Equipment, Egypt")
        leads = LeadMatchResponse.model_validate_json((Path(s["folder"]) / "leads.json").read_text(encoding="utf-8"))
        with psycopg.connect(live_dsn) as c:
            found = c.execute("SELECT count(*) FROM core.companies WHERE company_key = ANY(%s)",
                              ([lead.id for lead in leads.leads],)).fetchone()[0]
        check(found == len(leads.leads), "every live lead exists in the collector's database")
        check(sum(1 for lead in leads.leads if lead.country == "EG") >= 10, "most leads are in the client's country")
        with psycopg.connect(live_dsn) as c:
            linked = {row[0] for row in c.execute(
                """SELECT DISTINCT company_key FROM analytics.company_sources WHERE company_key = ANY(%s)
                   AND coalesce(source_url, '') <> ''""", ([lead.id for lead in leads.leads],)).fetchall()}
        check(linked and all(bool(lead.source_urls) == (lead.id in linked) for lead in leads.leads),
              "every live lead whose company has a source link keeps it (" + str(len(linked)) + " of "
              + str(len(leads.leads)) + "; bulk datasets such as Overture / Foursquare have no page per company)")
        s = run(w.run_one("https://no-such-company.invalid", CompanyInput(website_url="https://no-such-company.invalid"),
                          args, repo, print))
        check(s["status"] == "needs_input", "a website that does not exist: questions, not invented leads")
        repo.close()

print("\n" + ("all workflow checks passed" if not FAIL else str(len(FAIL)) + " FAILED:\n  " + "\n  ".join(FAIL)))
sys.exit(1 if FAIL else 0)
