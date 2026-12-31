"""
Tests for collector v2 (harness/collector/). No internet, no model.
Pure tests always run. Database tests run when JUSOOR_TEST_PG_DSN points to an empty test database
(its collector schemas are dropped and created again).

    PYTHONPATH=. JUSOOR_TEST_PG_DSN=postgresql://jusoor@127.0.0.1:5433/jusoor_test ../../.venv/Scripts/python.exe -m tests.test_collector
"""
import json
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from harness import config, storage  # noqa: E402

TMP = tempfile.mkdtemp(prefix="jusoor_collector_test_")
config.SNAPSHOT_DIR = os.path.join(TMP, "snapshots")

from harness.collector import clean, discovery, fetcher, people, structured, supervisor  # noqa: E402

FAIL = []


def check(cond, msg):
    print(("ok   " if cond else "FAIL ") + msg)
    if not cond:
        FAIL.append(msg)


# ---------------------------------------------------------------- structured extraction
LOCAL_BUSINESS = """<html><head><title>Nile Steel | Home</title>
<script type="application/ld+json">{"@context": "https://schema.org", "@graph": [
 {"@type": "WebSite", "name": "Nile Steel website", "url": "https://nilesteel.com.eg"},
 {"@type": "Person", "name": "Ahmed Ali", "telephone": "+201000000000", "email": "ahmed@nilesteel.com.eg"},
 {"@type": "HardwareStore", "name": "Nile Steel Co.", "url": "https://nilesteel.com.eg",
  "telephone": "02 2345 6789", "email": "info@nilesteel.com.eg",
  "description": "Steel bars and sheets for construction projects across Egypt.",
  "address": {"@type": "PostalAddress", "streetAddress": "12 Industrial Zone", "addressLocality": "Cairo",
              "addressCountry": "EG"},
  "geo": {"latitude": 30.05, "longitude": 31.25}}]}</script></head>
<body><a href="/contact-us">Contact us</a><a href="/about">About</a><a href="https://facebook.com/x">fb</a></body></html>"""

rec = structured.extract_company(LOCAL_BUSINESS, "https://nilesteel.com.eg/")
check(rec.get("company_name") == "Nile Steel Co.", "JSON-LD: organisation name (not the WebSite, not the Person)")
check(rec.get("phone") == "02 2345 6789" and rec.get("email") == "info@nilesteel.com.eg", "JSON-LD: phone and generic email")
check(rec.get("industry") == "Hardware Store", "JSON-LD: specific @type becomes the industry")
check(rec.get("city") == "Cairo" and rec.get("lat") == 30.05, "JSON-LD: address and geo")
check("json_ld" in rec.get("_method", []), "method recorded")
check("Ahmed" not in json.dumps(rec), "a schema.org Person never becomes the record")
check(structured.contact_links(LOCAL_BUSINESS, "https://nilesteel.com.eg/") ==
      ["https://nilesteel.com.eg/contact-us", "https://nilesteel.com.eg/about"], "contact links: same site, max 2")

OG_ONLY = """<html><head><title>Welcome - Gulf Pack</title><meta property="og:site_name" content="Gulf Pack Industries">
<meta name="description" content="Gulf Pack makes plastic packaging for food factories in the UAE."></head>
<body><a href="tel:+97142223333">call</a><a href="mailto:sales@gulfpack.ae">mail</a>
<a href="mailto:john.smith@gulfpack.ae">John</a></body></html>"""
rec = structured.extract_company(OG_ONLY, "https://gulfpack.ae/")
check(rec.get("company_name") == "Gulf Pack Industries", "OpenGraph site name")
check(rec.get("phone") == "+97142223333" and rec.get("email") == "sales@gulfpack.ae", "tel: and generic mailto: links")
check(rec.get("website") == "https://gulfpack.ae", "website from the page address")

NAMED_ONLY = """<html><head><script type="application/ld+json">{"@type": "Organization", "name": "Acme",
"email": "mohamed.hassan@acme.com.sa"}</script></head><body></body></html>"""
check("email" not in structured.extract_company(NAMED_ONLY, "https://acme.com.sa/"), "named mailbox dropped (may be a person)")

PERSON_ONLY = """<html><head><script type="application/ld+json">{"@type": "Person", "name": "Sara K",
"telephone": "+971500000000"}</script><title>Sara K</title></head><body></body></html>"""
rec = structured.extract_company(PERSON_ONLY, "https://sarak.ae/")
check("phone" not in rec, "a Person page gives no phone")

DIRECTORY = "<html><body>" + "".join(
    '<div class="card"><h3>Company %d</h3><a href="tel:+2012345678%02d">call</a></div>' % (i, i) for i in range(10)) + "</body></html>"
check(structured.looks_like_directory(DIRECTORY, "https://dir.example.com/"), "10 phones on one page: a directory")
check(not structured.looks_like_directory(LOCAL_BUSINESS, "https://nilesteel.com.eg/"), "one company: not a directory")

check(structured.looks_like_directory("<html><head><title>دليل ايمكس | أكبر دليل للشركات</title></head><body>x</body></html>",
                                      "https://imex.example/"), "a site that calls itself a directory (Arabic)")
check(structured.looks_like_directory('<html><head><meta property="og:site_name" content="Construction Companies List">'
                                      "</head></html>", "https://ccl.example/"), "a companies list site")
check(fetcher.is_challenge("<html><head><title>Verify Your Access</title></head></html>"),
      "a bot check page with status 200 counts as a block")
check(not fetcher.is_challenge(LOCAL_BUSINESS), "a company page is not a bot check")
check(clean.clean_desc("Just another WordPress site", "X") is None, "site-builder placeholder text is not a description")

# ---------------------------------------------------------------- decision makers
for title, group in [("Founder & CEO", "owner"), ("Procurement Director", "procurement"), ("General Manager", "executive"),
                     ("Chief Financial Officer", "executive"), ("Factory Manager", "management"), ("مدير المشتريات", "procurement"),
                     ("المدير العام", "executive"), ("Accountant", None), ("Product Owner", None), ("Former CEO", None),
                     ("Assistant to the CEO", None), ("HR Business Partner", None), ("Social Media Manager", None), (None, None)]:
    check(people.role_group(title) == group, "title " + str(title) + " -> " + str(group))

TEAM = '''<html><head><script type="application/ld+json">{"@graph": [
 {"@type": "Organization", "@id": "#org", "name": "Nile Steel Co.", "url": "https://www.nilesteel.com.eg",
  "founder": {"@type": "Person", "name": "Mona Adel"},
  "employee": [{"@type": "Person", "name": "Karim Nabil", "jobTitle": "Procurement Manager",
                "email": "karim@nilesteel.com.eg", "sameAs": ["https://www.linkedin.com/in/karim-n?x=1"]},
               {"@type": "Person", "name": "Office Clerk", "jobTitle": "Clerk"}]},
 {"@type": "Person", "name": "Hany Samir", "jobTitle": "General Manager", "worksFor": {"@id": "#org"},
  "email": "hany.samir@gmail.com", "telephone": "01001234567"},
 {"@type": "Person", "name": "Client Boss", "jobTitle": "CEO", "worksFor": {"@type": "Organization", "name": "Other Co"}},
 {"@type": "Person", "name": "Blog Author", "jobTitle": "Director"}]}</script></head><body>
 <a href="/our-team">Our team</a></body></html>'''
got = {p["full_name"]: p for p in people.extract(TEAM, "https://nilesteel.com.eg/our-team")}
check(set(got) == {"Mona Adel", "Karim Nabil", "Hany Samir"},
      "decision makers of this company only (no clerk, no client's CEO, no article author): " + str(sorted(got)))
company = {"company_name": "Nile Steel Co.", "domain": "nilesteel.com.eg", "country": "EG", "company_key": "d:nilesteel.com.eg|EG"}
karim, hany = people.clean(got["Karim Nabil"], company), people.clean(got["Hany Samir"], company)
check(karim["email"] == "karim@nilesteel.com.eg" and karim["profile_url"] == "https://www.linkedin.com/in/karim-n",
      "work email on the company's domain and the published profile link kept")
check(hany["email"] is None and hany["phone"] == "+201001234567", "gmail address dropped, published phone kept (E.164)")
check(people.clean({"full_name": "Ali Omar", "job_title": "CEO", "email": "ali@other.com"}, company)["email"] is None,
      "an email on another domain is dropped")
check(people.clean({"full_name": "Admin", "job_title": "CEO"}, company) is None
      and people.clean({"full_name": "Nile Steel Co", "job_title": "Owner"}, company) is None,
      "one-word names and the company marked as a person are dropped")
check(people.extract(LOCAL_BUSINESS, "https://nilesteel.com.eg/") == [], "a Person without a title is not a decision maker")
check(structured.contact_links(TEAM, "https://nilesteel.com.eg/", 1, structured.TEAM_WORDS)
      == ["https://nilesteel.com.eg/our-team"], "team page link found")

# ---------------------------------------------------------------- JavaScript pages
SHELL = '<html><head><script src="a.js"></script><script src="b.js"></script></head><body><div id="root"></div></body></html>'
check(fetcher.needs_js(SHELL), "empty React shell needs a browser")
check(not fetcher.needs_js(LOCAL_BUSINESS + "<p>" + "Steel products and services. " * 30 + "</p>"), "normal page: HTTP is enough")
check(not fetcher.needs_js(""), "empty answer is an error, not a JavaScript page")

# ---------------------------------------------------------------- clean / key / level
base = {"company_name": "Nile Steel Co.", "country": "EG", "website": "https://nilesteel.com.eg",
        "source_record_id": "nilesteel.com.eg"}
rec, reasons = clean.to_company(base)
check(rec["company_key"] == "d:nilesteel.com.eg|EG", "key from the domain")
check(rec["data_level"] == "bronze" and rec["outreach_readiness"] == "seed", "no contact: bronze, seed")
rec, _ = clean.to_company(dict(base, phone="02 2345 6789", industry="Hardware Store"))
check(rec["phone"] == "+20223456789" and rec["data_level"] == "silver", "phone E.164 + industry: silver")
rec, _ = clean.to_company(dict(base, phone="02 2345 6789", industry="Hardware Store",
                               description="Steel bars and sheets for construction projects."))
check(rec["data_level"] == "gold", "contact + industry + description: gold")
rec, _ = clean.to_company(dict(base, description="Call us on 0223456789 today please"))
check(rec["description"] is None, "description with a phone number dropped")
rec, _ = clean.to_company(dict(base, email="ahmed.ali@nilesteel.com.eg"))
check(rec["email"] is None, "named mailbox dropped in cleaning too")
rec, _ = clean.to_company({"company_name": "Gulf Pack", "website": "https://gulfpack.ae", "source_record_id": "x"})
check(rec is not None and rec["country"] == "AE", "country from the .ae domain when the page gives none")
rec, reasons = clean.to_company({"company_name": "X", "country": "EG"})
check(rec is None and reasons, "one-letter name rejected with a reason")
rec, _ = clean.to_company({"company_name": "Riyadh Foods", "country": "SA", "city": "Riyadh", "source_record_id": "r1"})
check(rec["company_key"].startswith("n:"), "no domain: key from name + country + city")

# ---------------------------------------------------------------- supervisor plan
cfg = dict(supervisor.CONFIG, reserve_mb=1300, max_http=20, max_browser=2, load_cap=1.8)
check(supervisor.plan(3000, 0.5, 30, 0, 0, 0, 60, 450, cfg) == (20, 0), "1700 MB free, 30 sites: 20 HTTP workers (the cap)")
check(supervisor.plan(1600, 0.5, 30, 5, 0, 0, 60, 450, cfg) == (5, 0), "300 MB free: 5 HTTP workers, no browser")
check(supervisor.plan(2500, 0.5, 3, 5, 0, 0, 60, 450, cfg) == (3, 2), "3 sites: 3 HTTP; browser sites: 2 browsers (max)")
check(supervisor.plan(1000, 0.5, 30, 5, 10, 2, 60, 450, cfg) == (0, -1), "below the reserve: stop a browser worker first")
check(supervisor.plan(1000, 0.5, 30, 5, 10, 0, 60, 450, cfg) == (-1, 0), "below the reserve, no browser: stop an HTTP worker")
check(supervisor.plan(3000, 2.5, 30, 5, 2, 0, 60, 450, cfg) == (0, 0), "load over the cap: no new worker")
check(supervisor.plan(3000, 0.5, 0, 0, 0, 0, 60, 450, cfg) == (0, 0), "no site with work: no worker")

# ---------------------------------------------------------------- discovery helpers
qs = discovery.build_queries([{"id": "food", "en": "food factory", "ar": "مصنع أغذية"}],
                             {"EG": {"en": "Egypt", "ar": "مصر", "cities_en": ["Cairo"], "cities_ar": ["القاهرة"]}})
check([q["query"] for q in qs] == ["food factory Cairo Egypt", "مصنع أغذية القاهرة"], "queries: English + Arabic per city")
check(discovery.country_of("acme.com.sa") == "SA" and discovery.country_of("acme.com") is None, "country from domain ending")
check(not discovery.wanted_host("www.facebook.com") and not discovery.wanted_host("en.wikipedia.org"), "social / global sites skipped")
check(not discovery.wanted_host("mof.gov.eg") and not discovery.wanted_host("cu.edu.eg"), "government and universities skipped")
check(discovery.wanted_host("nilesteel.com.eg"), "a company domain is kept")

# ---------------------------------------------------------------- keyword dictionary
KW = discovery.load_keywords()
kws = discovery.keywords(KW)
words = [k["keyword"] for k in kws]
check(len(words) >= 20000, "keyword dictionary: 20,000+ keywords (" + str(len(words)) + ")")
check(len(words) == len(set(words)), "keywords are unique")
check({"مصنع بوليمر", "تاجر أخشاب", "timber trader", "polymer factory"} <= set(words),
      "specific keywords: مصنع بوليمر, تاجر أخشاب, timber trader, polymer factory")
check(len({k["category"] for k in kws[:30]}) == 30, "first keywords spread over all 30 categories")
gen = discovery.keyword_queries(KW, kws)
first = [next(gen) for _ in range(8)]
check(first[0]["query"].endswith(" Egypt") or first[0]["query"].endswith(" مصر"), "keyword with the country name first")
check([q["country"] for q in first[:4]] == ["EG", "SA", "AE", "KW"], "each keyword in all four countries")
mini = {"forms": {"goods": {"ar": ["مصنع", "تاجر"], "en": ["factory"]}},
        "places": {"EG": {"name": ["Egypt", "مصر"], "cities": [["Cairo", "القاهرة"], ["Giza", "الجيزة"]]},
                   "KW": {"name": ["Kuwait", "الكويت"], "cities": [["Hawalli", "حولي"]]}},
        "categories": [{"id": "wood", "forms": "goods", "ar": ["أخشاب"], "en": ["timber"]}]}
mq = [q["query"] for q in discovery.keyword_queries(mini)]
check(mq[:2] == ["مصنع أخشاب مصر", "مصنع أخشاب الكويت"] and "تاجر أخشاب الجيزة" in mq and "timber factory Hawalli" in mq,
      "queries: keyword + country, then + each city")
wood = {"title": "شركة الراشد للأخشاب", "url": "https://alrashedwood.com/"}
disk = {"title": "Hard drives and server parts", "url": "https://harddrivesdirect.com/"}
check(discovery.relevant(wood, discovery.term_words("أخشاب")) and not discovery.relevant(disk, discovery.term_words("أخشاب")),
      "relevance: a wood company kept for أخشاب, a hard drive shop dropped")
check(discovery.relevant({"title": "Gulf Timber LLC", "url": "https://x.ae/"}, discovery.term_words("timber")),
      "relevance: English term in the title")
check(not discovery.relevant({"title": "Iron deficiency? Garden environment tips", "url": "https://g.com/"},
                             discovery.term_words("lead")) and
      not discovery.relevant({"title": "Healthy environment for plants", "url": "https://g.com/"}, discovery.term_words("iron")),
      "relevance: English words match whole words only (iron is not in environment)")
check(len(mq) == len(set(mq)) == 3 * (2 + 2 + 1), "every keyword x place once (a country without a 2nd city skipped)")

check(fetcher.block_kind({"status": 200, "html": "<title>Just a moment...</title>"}) == "captcha_challenge"
      and fetcher.block_kind({"status": 403, "html": "<p>no</p>"}) == "forbidden"
      and fetcher.block_kind({"status": 429}) == "rate_limited"
      and fetcher.block_kind({"status": 202, "html": "<p>captcha</p>"}) == "captcha_challenge",
      "block kind: CAPTCHA page, 403, 429, bot-check markers with status 202")

# ---------------------------------------------------------------- extraction / cleaning fixes (gold sample 2026-12-19)
footer = '<script type="application/ld+json">{"@type": "WPFooter", "name": "Al-Daajani"}</script><title>Al-Daajani</title>'
check(structured.extract_company(footer, "https://al-daajani.com/").get("industry") is None,
      "WPFooter is a page part, not an industry")
hvac = '<script type="application/ld+json">{"@type": "HVACBusiness", "name": "HVAC Souk &amp; Co"}</script>'
got = structured.extract_company(hvac, "https://hvacsouk.ae/")
check(got.get("industry") == "HVAC Business" and got.get("company_name") == "HVAC Souk & Co",
      "acronym type split (HVAC Business) and &amp; turned into &")
check(clean.phone_country("+919081444020") == "foreign" and clean.phone_country("97144560833") == "AE"
      and clean.phone_country("+201025990001") == "EG" and clean.phone_country("0501234567") is None,
      "country from the phone code (with or without +), foreign code, local number has none")
india, why = clean.to_company({"company_name": "Rich Daddy", "website": "https://therichdaddyinternational.com",
                               "phone": "+919081444020", "_country_hint": "AE", "source_record_id": "x"})
check(india is None and "outside" in why[0], "a .com site with a +91 phone is dropped, not saved as AE")
tyres, _ = clean.to_company({"company_name": "Tyres Cart", "website": "https://tyrescart.com", "phone": "+971552647373",
                             "_country_hint": "KW", "source_record_id": "x"})
check(tyres["country"] == "AE", "a .com site: the phone code beats the search query country")
local, _ = clean.to_company({"company_name": "Nile Wood", "website": "https://nilewood.com.eg", "phone": "+971552647373",
                             "_country_hint": "SA", "source_record_id": "x"})
check(local["country"] == "EG", "a local domain ending (.com.eg) beats everything")
wood, _ = clean.to_company({"company_name": "شركة الراشد للأخشاب", "website": "https://alrashedwood.com",
                            "phone": "+966112345678", "_country_hint": "SA", "_category_hint": "wood_timber",
                            "source_record_id": "x"})
check(wood["industry"] == "Wood & Timber" and wood["industry_source"] == "search_category" and wood["data_level"] == "silver",
      "industry from the search category when the name mentions its term: silver")
disk, _ = clean.to_company({"company_name": "Hard Disk Direct", "website": "https://harddiskdirect.com",
                            "phone": "+966112345678", "_country_hint": "SA", "_category_hint": "wood_timber",
                            "source_record_id": "x"})
check(disk["industry"] is None and disk["data_level"] == "bronze", "off-topic site does not get the search category")

# a database error (e.g. a schema change while running) must not kill a worker
import asyncio as _asyncio  # noqa: E402
from harness.collector import frontier as _frontier, worker as _worker  # noqa: E402


class _Conn:
    closed = broken = False


_calls = {"n": 0}
_real_claim = _frontier.claim


def _flaky_claim(conn, browser):
    _calls["n"] += 1
    if _calls["n"] == 1:
        raise RuntimeError("cached plan must not change result type")
    w.stop.set()
    return None


_stats = {}
w = _worker.Worker("t", _Conn(), None, False, _stats, {})
_frontier.claim = _flaky_claim
_real_sleep = _asyncio.sleep
_worker.asyncio.sleep = lambda s: _real_sleep(0)
try:
    _asyncio.run(w.loop())
finally:
    _frontier.claim = _real_claim
    _worker.asyncio.sleep = _real_sleep
check(_calls["n"] == 2 and _stats.get("db_errors") == 1 and "cached plan" in _stats.get("last_db_error", ""),
      "a database error is counted and the worker keeps going")

# data budget full: the worker records why and stops; the supervisor sees it (and refuses to start with no room)
from harness import storage as _storage  # noqa: E402
_bstats = {}
wb = _worker.Worker("b", _Conn(), None, False, _bstats, {})
_bclaims = {"n": 0}


def _one_claim(conn, browser):
    _bclaims["n"] += 1
    return {"item_id": 1, "site": {}, "url": "https://x.example/"} if _bclaims["n"] == 1 else None


async def _full(item):
    raise _storage.BudgetExceeded("data budget reached: 5001 MB used of 5000 MB")


async def _no_finish(item, error):
    return None


wb.handle, wb.safe_finish = _full, _no_finish
_frontier.claim = _one_claim
try:
    _asyncio.run(_asyncio.wait_for(wb.loop(), 5))
finally:
    _frontier.claim = _real_claim
check(wb.stop.is_set() and _bstats.get("budget_stop") == 1 and "5000 MB" in _bstats.get("budget_full", ""),
      "budget full: the worker stops and records why (the supervisor then ends the run)")
_sup = supervisor.Supervisor.__new__(supervisor.Supervisor)
_sup.stats, _sup.log = {}, lambda m: None
_old_budget = config.BUDGET_MB
config.BUDGET_MB = 0.001
check(_sup.budget_full() and "budget reached" in _sup.stats["budget_full"], "budget full at the start: no run")
config.BUDGET_MB = 100000
_sup.stats = {}
check(not _sup.budget_full() and "budget_full" not in _sup.stats, "room in the budget: the run goes ahead")
config.BUDGET_MB = _old_budget
check(config.BUDGET_MB >= 5000 or os.environ.get("JUSOOR_BUDGET_MB"), "default data budget is 5000 MB")

# ---------------------------------------------------------------- database tests
DSN = os.environ.get("JUSOOR_TEST_PG_DSN")
if not DSN:
    print("skip database tests (set JUSOOR_TEST_PG_DSN to an empty test database)")
else:
    from harness.collector import db, frontier, pipeline
    conn = db.connect(DSN)
    for schema in ("app", "work", "crawl", "staging", "core", "gold", "silver", "bronze", "analytics", "meta", "discovery"):
        conn.execute("DROP SCHEMA IF EXISTS " + schema + " CASCADE")
    db.init_schema(conn)
    db.init_schema(conn)
    check(True, "schema created twice (idempotent)")

    config.DELAY_SECONDS = 2.0
    a = frontier.add_site(conn, "a.example.com", "company_site", "active", "test")
    b = frontier.add_site(conn, "b.example.com", "company_site", "active", "test")
    check(frontier.add_site(conn, "a.example.com", "company_site", "active", "test") == a, "same domain: same site")
    check(frontier.enqueue(conn, a, "https://a.example.com/", "home"), "enqueue")
    check(not frontier.enqueue(conn, a, "https://a.example.com/", "home"), "same URL twice: refused")
    frontier.enqueue(conn, a, "https://a.example.com/contact", "contact")
    frontier.enqueue(conn, b, "https://b.example.com/", "home")
    first, second = frontier.claim(conn, False), frontier.claim(conn, False)
    third = frontier.claim(conn, False)
    check(first and second and {first["site_id"], second["site_id"]} == {a, b}, "two sites: two claims")
    check(third is None, "same site again within 2 s: nothing to claim (politeness)")
    conn2 = db.connect(DSN)
    check(frontier.claim(conn2, False) is None, "another worker (connection) gets nothing from a waiting site")
    time.sleep(2.1)
    again = frontier.claim(conn2, False)
    check(again is not None and again["url"] == "https://a.example.com/contact", "after the delay the next page of site a")
    times = conn.execute("SELECT next_allowed_at FROM crawl.sites WHERE site_id = %s", (a,)).fetchone()
    check(times is not None, "next_allowed_at moved")
    frontier.enqueue(conn, b, "https://b.example.com/about", "contact")
    frontier.block_site(conn, b, "blocked at https://b.example.com/ (status 403)", "forbidden",
                        "https://b.example.com/", 403)
    time.sleep(2.1)
    check(frontier.claim(conn, False) is None, "blocked site is never claimed")
    check(conn.execute("SELECT state FROM crawl.frontier WHERE url = 'https://b.example.com/about'").fetchone()["state"]
          == "skipped", "blocked site: its queue skipped")
    blocked = conn.execute("SELECT * FROM meta.blocked_sites WHERE domain = 'b.example.com'").fetchone()
    check(blocked and blocked["block_kind"] == "forbidden" and blocked["http_status"] == 403
          and blocked["blocked_url"] == "https://b.example.com/" and blocked["times_blocked"] == 1
          and blocked["review_status"] == "new", "blocked site saved in meta.blocked_sites (kind, status, URL, review)")
    frontier.block_site(conn, b, "blocked at https://b.example.com/x (status 429)")
    again_row = conn.execute("SELECT * FROM meta.blocked_sites WHERE domain = 'b.example.com'").fetchone()
    check(again_row["times_blocked"] == 2 and again_row["block_kind"] == "rate_limited",
          "blocked again: one row, count up, kind from the reason")
    old_style = frontier.add_site(conn, "old.example.com", "company_site", "active", "test")
    frontier.set_site(conn, old_style, "blocked", "blocked at https://old.example.com/ (status 202)")
    db.init_schema(conn)
    old_row = conn.execute("SELECT * FROM meta.blocked_sites WHERE domain = 'old.example.com'").fetchone()
    check(old_row and old_row["block_kind"] == "captcha_challenge" and old_row["blocked_url"] == "https://old.example.com/",
          "sites blocked before the table existed are copied in (status 202 = bot-check page)")
    c = frontier.add_site(conn, "c.example.com", "company_site", "active", "test")
    frontier.enqueue(conn, c, "https://c.example.com/", "home")
    frontier.set_needs_browser(conn, c)
    check(frontier.claim(conn, False) is None and frontier.claim(conn, True)["site_id"] == c,
          "a JavaScript site goes to browser workers only")
    check(frontier.ready_count(conn, True) == 0, "ready count")

    # pipeline: new, merge to silver, reject, provenance, stable id
    pipeline.stage(conn, "web_discovery", a, {"company_name": "Nile Steel Co.", "country": "EG",
                                              "website": "https://nilesteel.com.eg", "source_record_id": "nilesteel.com.eg",
                                              "_url": "https://nilesteel.com.eg/"})
    counts = pipeline.process(conn)
    row = conn.execute("SELECT * FROM core.companies WHERE company_key = 'd:nilesteel.com.eg|EG'").fetchone()
    check(counts.get("new_bronze") == 1 and row["data_level"] == "bronze", "new company: bronze")
    first_id = row["company_id"]
    pipeline.stage(conn, "dir_test", None, {"company_name": "Nile Steel", "country": "EG", "website": "nilesteel.com.eg",
                                          "phone": "0223456789", "industry": "Steel", "source_record_id": "123",
                                          "source_url": "https://www.egydir.com/x/123"})
    pipeline.stage(conn, "dir_test", None, {"company_name": "", "country": "EG", "source_record_id": "124"})
    counts = pipeline.process(conn)
    row = conn.execute("SELECT * FROM core.companies WHERE company_key = 'd:nilesteel.com.eg|EG'").fetchone()
    check(counts.get("up_silver") == 1 and row["data_level"] == "silver", "same domain from a 2nd source: merged, up to silver")
    check(row["company_id"] == first_id and row["company_name"] == "Nile Steel Co.", "id kept, first name kept")
    check(row["source_count"] == 2, "source_count 2")
    check(conn.execute("SELECT count(*) AS n FROM analytics.company_sources WHERE company_key = 'd:nilesteel.com.eg|EG'")
          .fetchone()["n"] == 2, "two source links")
    check(conn.execute("SELECT count(*) AS n FROM analytics.level_changes WHERE company_id = %s", (first_id,))
          .fetchone()["n"] == 2, "level changes: new bronze, then silver")
    check(conn.execute("SELECT count(*) AS n FROM silver.companies").fetchone()["n"] == 1, "silver view")
    # decision makers: stored with their page, refreshed not doubled, removed for good on request
    def team_page(title):
        pipeline.stage(conn, "web_discovery", a, {"company_name": "Nile Steel Co.", "country": "EG",
                       "website": "https://nilesteel.com.eg", "source_record_id": "nilesteel.com.eg",
                       "_url": "https://nilesteel.com.eg/our-team", "decision_makers": [
                           {"full_name": "Karim Nabil", "job_title": title, "email": "karim@nilesteel.com.eg"},
                           {"full_name": "Office Clerk", "job_title": "Clerk"}]})
        return pipeline.process(conn)
    team_page("Procurement Manager")
    check("error" not in team_page("Procurement Director"), "team pages processed")
    rows = conn.execute("SELECT * FROM core.decision_makers").fetchall()
    check(len(rows) == 1 and rows[0]["job_title"] == "Procurement Director" and rows[0]["role_group"] == "procurement"
          and rows[0]["source_url"] == "https://nilesteel.com.eg/our-team", "one row per person, newest title, page kept")
    check(people.forget(conn, "d:nilesteel.com.eg|EG", "KARIM NABIL") == 1 and conn.execute(
        "SELECT count(*) AS n FROM staging.records WHERE record::text LIKE '%Karim%'").fetchone()["n"] == 0,
        "removal request: row and raw copy deleted")
    team_page("Procurement Director")
    check(conn.execute("SELECT count(*) AS n FROM core.decision_makers").fetchone()["n"] == 0,
          "a removed person is not stored again by a later crawl")
    # names that a newer reader finds in the pages we already saved, without visiting the sites again
    page_html = """<html><body><h2>Our Team</h2><div><h4>Karim Nabil</h4><p>Procurement Director</p></div>
                   <div><h4>Mona Adel</h4><p>General Manager</p></div></body></html>"""
    about = "https://nilesteel.com.eg/about-us"
    pipeline.stage(conn, "web_discovery", a, {"company_name": "Nile Steel Co.", "country": "EG", "website": "https://nilesteel.com.eg",
                   "source_record_id": "nilesteel.com.eg", "_url": about, "_snapshot": storage.save_snapshot("web_discovery", about, page_html)})
    pipeline.process(conn)
    trial = pipeline.people_from_saved_pages(conn)
    check(trial["people"] == 2 and trial["saved"] == 0 and conn.execute("SELECT count(*) AS n FROM core.decision_makers").fetchone()["n"] == 0,
          "saved pages: a trial counts and saves nothing " + str(trial))
    pipeline.people_from_saved_pages(conn, save=True)
    rows = conn.execute("SELECT * FROM core.decision_makers").fetchall()
    check([r["full_name"] for r in rows] == ["Mona Adel"] and rows[0]["source_url"] == about,
          "saved pages: stored with the page, and the person who asked to be removed stays out")
    conn.execute("DELETE FROM core.decision_makers")
    # trial rows of an unapproved agent source stay in staging
    pipeline.stage(conn, "trial_dir", None, {"company_name": "Trial Co", "country": "EG", "source_record_id": "t1"})
    counts3 = pipeline.process(conn, held={"trial_dir"})
    check(counts3 == {} and conn.execute("SELECT count(*) AS n FROM core.companies WHERE company_name = 'Trial Co'")
          .fetchone()["n"] == 0, "trial source rows are held, not put in the company tables")
    check(pipeline.process(conn, held=set()).get("new_bronze") == 1, "after approval the held rows go in")
    # a silver company from the old warehouse without an industry in its row: a merge must not demote it
    conn.execute("""INSERT INTO core.companies (company_key, normalized_name, company_name, country, phone,
                    outreach_readiness, data_level) VALUES ('d:aoi.org.eg|EG', 'aoi', 'AOI', 'EG', '+20225182385',
                    'medium', 'silver')""")
    pipeline.stage(conn, "dir_test", None, {"company_name": "AOI", "country": "EG", "website": "aoi.org.eg",
                                          "source_record_id": "125"})
    counts2 = pipeline.process(conn)
    merged_row = pipeline.merged({"industry": "Wood & Timber", "industry_source": "search_category", "data_level": "silver",
                                  "phone": "+20223456789"},
                                 {"industry": "Furniture Store", "industry_source": "page"})
    check(merged_row["industry"] == "Furniture Store" and merged_row["industry_source"] == "page",
          "merge: the company's own page industry replaces the search category")
    kept = pipeline.merged({"industry": "Steel", "industry_source": None, "data_level": "silver", "phone": "+2022"},
                           {"industry": "Metal Works", "industry_source": "page"})
    check(kept["industry"] == "Steel" and kept["industry_source"] is None, "merge: an existing industry is kept with its source")
    check(counts2.get("merged") == 1 and conn.execute(
        "SELECT data_level FROM core.companies WHERE company_key = 'd:aoi.org.eg|EG'").fetchone()["data_level"] == "silver",
        "merge never lowers a level")
    check(counts.get("rejected") == 1 and conn.execute("SELECT count(*) AS n FROM meta.rejected_companies")
          .fetchone()["n"] == 1, "empty name rejected with a reason")
    check(conn.execute("SELECT count(*) AS n FROM staging.records WHERE processed_at IS NULL").fetchone()["n"] == 0,
          "every staged record processed")
    # search pass: never stops on an empty result, digs deeper on productive queries, skips what already ran
    real_categories, real_keywords = discovery.load_categories, discovery.load_keywords
    discovery.load_categories = lambda: {"categories": [], "countries": {}}
    discovery.load_keywords = lambda: mini
    calls = []

    def fake_search(query, page, term=None):
        calls.append((query, page))
        if query == "مصنع أخشاب مصر":
            return ["https://wood" + str(page) + "-" + str(i) + ".com.eg/" for i in range(3)], None
        return [], None

    out = discovery.search_pass(conn, 2, search=fake_search, pause=0)
    check(("مصنع أخشاب مصر", 2) in calls and ("مصنع أخشاب مصر", 3) in calls and out["deep_pages"] == 2,
          "a productive query gets result pages 2 and 3")
    check(out["searxng_queries"] == 8 and out["searxng_new"] == 9,
          "few new sites: keeps searching past max_queries (up to 4x): " + str(out["searxng_queries"]))
    calls.clear()
    out2 = discovery.search_pass(conn, 2, search=fake_search, pause=0)
    check(calls and calls[0][0] not in {"مصنع أخشاب مصر", "مصنع أخشاب الكويت"}, "next pass: queries already run are skipped")
    calls.clear()
    conn.execute("DELETE FROM discovery.queries")
    out3 = discovery.search_pass(conn, 50, search=lambda q, p, term=None: ([], "engines unresponsive"), pause=0)
    check(out3["searxng_queries"] == discovery.ENGINE_FAILS_STOP and out3["searxng"].startswith("stopped"),
          "engines not answering 5 times in a row: pass ends (no hammering)")
    check(conn.execute("SELECT count(*) AS n FROM discovery.queries WHERE error = 'engines unresponsive'")
          .fetchone()["n"] == 5, "unanswered queries kept for a later retry")
    conn.execute("DELETE FROM discovery.queries")
    out4 = discovery.search_pass(conn, 50, search=lambda q, p, term=None: ([], None), pause=0)
    check(out4["searxng_queries"] == discovery.UNRELATED_STOP and out4["searxng"] == discovery.UNRELATED_STOPPED,
          "nothing useful many times in a row: the engine gives unrelated pages, pass ends")
    check(not discovery.done_queries(conn), "its queries are not counted as done: they run again later")
    conn.execute("UPDATE discovery.queries SET ran_at = now() - interval '30 days', error = NULL")
    left = list(discovery.query_stream(conn, discovery.done_queries(conn)))
    check(any(q["tier"] == "again" for q in left), "every query run: old ones run again after JUSOOR_REQUERY_DAYS")
    discovery.load_categories, discovery.load_keywords = real_categories, real_keywords

    # while Devin runs, a new trial source is not crawled by the collector (Devin may be running its trial)
    real_load, real_expand = discovery.sources.load_sources, discovery.expand_urls
    discovery.sources.load_sources = lambda: {"dir_new": {"kind": "web", "contract": "company", "country": "EG",
                                                          "extract": {"mode": "css"}, "approved": False,
                                                          "rules_from": "sources.agent.yaml"}}
    discovery.expand_urls = lambda spec: [{"url": "https://newdir.example.com/list", "context": {}}]
    check(discovery.seed_rule_sources(conn, operator_busy=True) == 0 and conn.execute(
        "SELECT 1 FROM crawl.sites WHERE source_id = 'dir_new'").fetchone() is None,
        "Devin working: a new trial source waits")
    check(discovery.seed_rule_sources(conn, operator_busy=False) == 1, "Devin done: the trial source is seeded")
    check(discovery.seed_rule_sources(conn, operator_busy=True) == 1, "a trial source already crawled keeps going")
    discovery.sources.load_sources, discovery.expand_urls = real_load, real_expand
    pid_file = os.path.join(TMP, "devin.pid")
    check(not discovery.operator_running(pid_file), "no pid file: operator not running")
    with open(pid_file, "w") as handle:
        handle.write(str(os.getpid()))
    check(not discovery.operator_running(pid_file), "pid of a process that is not Devin: not running")

    # reprocess: a company saved by older rules (foreign phone, saved as AE) is dropped; a good one is rebuilt
    conn.execute("""INSERT INTO core.companies (company_key, normalized_name, company_name, country, phone, industry,
                    description, outreach_readiness, data_level, domain)
                    VALUES ('d:richdaddy.com|AE', 'richdaddy', 'Rich Daddy', 'AE', '+919081444020', 'Search Results Page',
                    'Cosmetic manufacturer in India for private label brands', 'medium', 'gold', 'richdaddy.com')""")
    conn.execute("""INSERT INTO analytics.company_sources (company_key, source, source_record_id, source_url)
                    VALUES ('d:richdaddy.com|AE', 'web_discovery', 'richdaddy.com', 'https://richdaddy.com/')""")
    conn.execute("""INSERT INTO staging.records (source, record, processed_at, result) VALUES ('web_discovery', %s, now(),
                    'new_gold')""", (json.dumps({"company_name": "Rich Daddy", "website": "https://richdaddy.com",
                                                 "phone": "+919081444020", "_country_hint": "AE",
                                                 "source_record_id": "richdaddy.com", "_url": "https://richdaddy.com/"}),))
    pipeline.stage(conn, "web_discovery", None, {"company_name": "شركة النيل للأخشاب", "website": "https://nilewood.com",
                                                "phone": "+20223456789", "_country_hint": "EG",
                                                "_category_hint": "wood_timber", "source_record_id": "nilewood.com",
                                                "_url": "https://nilewood.com/"})
    pipeline.process(conn)
    redo = pipeline.reprocess_discovery(conn, "2000-01-01")
    check(redo["results"].get("rejected") == 1 and conn.execute(
        "SELECT count(*) AS n FROM core.companies WHERE domain = 'richdaddy.com'").fetchone()["n"] == 0,
        "reprocess: the +91 company saved as AE by older rules is dropped")
    nile = conn.execute("SELECT * FROM core.companies WHERE domain = 'nilewood.com'").fetchone()
    check(nile and nile["industry"] == "Wood & Timber" and nile["industry_source"] == "search_category"
          and nile["data_level"] == "silver", "reprocess: a good company rebuilt (industry from search, silver)")
    check(conn.execute("SELECT count(*) AS n FROM core.companies WHERE domain = 'nilesteel.com.eg'").fetchone()["n"] == 1,
          "reprocess: a company that also has another source is left alone")

    conn.close()
    conn2.close()

print()
print("FAILED: " + str(len(FAIL)) if FAIL else "all collector tests passed")
sys.exit(1 if FAIL else 0)
