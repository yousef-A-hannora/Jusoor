"""
Offline test of an agent-built source, end to end, on a fake company directory (no internet, no model):
save_rules checks -> trial run with company pages -> field coverage + hints -> pipeline stage (verification
on both pages, contract cleaning) -> warehouse (source_url) -> person approves -> the site changes ->
needs_repair -> runs refused -> rules fixed -> approved again.
Runs in a temporary data folder: the real data, rules and warehouse are not touched.

    PYTHONPATH=. ../../.venv/Scripts/python.exe -m tests.test_dynamic_source
"""
import asyncio
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from harness import config  # noqa: E402

TMP = tempfile.mkdtemp(prefix="jusoor_dynamic_test_")
config.DATA_DIR = TMP
config.RAW_DIR = os.path.join(TMP, "raw")
config.STAGED_DIR = os.path.join(TMP, "staged")
config.REPORT_DIR = os.path.join(TMP, "reports")
config.SNAPSHOT_DIR = os.path.join(TMP, "snapshots")
config.WAREHOUSE_PATH = os.path.join(TMP, "wh", "test.duckdb")
config.SOURCES_FILE = os.path.join(TMP, "sources.yaml")
config.AGENT_SOURCES_FILE = os.path.join(TMP, "sources.agent.yaml")
config.AGENT_TRIAL_DETAILS = 2

import duckdb  # noqa: E402

from harness import agent_tools, health, pipeline, robots, runner, sources, storage, tools  # noqa: E402
sys.path.insert(0, os.path.join(ROOT, "warehouse"))
import build  # noqa: E402

FAIL = []


def check(cond, msg):
    print(("ok   " if cond else "FAIL ") + msg)
    if not cond:
        FAIL.append(msg)


# ---------------------------------------------------------------- a fake directory site
CARD = "company-card"           # the test changes this later: "the site was redesigned"
SITE = {}


def list_page(cards):
    items = "".join('<div class="{cls}"><h3>{name}</h3><span class="city">Cairo</span>'
                    '<a class="more" href="/company/{id}">More</a></div>'.format(cls=CARD, name=n, id=i) for i, n in cards)
    return "<html><body><h1>Companies in Cairo</h1>" + items + "</body></html>"


def company_page(i, name, about=True):
    return ("<html><head><title>" + name + "</title></head><body><h1>" + name + "</h1>"
            '<a class="tel" href="tel:+20 2 1234 56' + str(10 + i) + '">Call</a>'
            '<a class="site" href="https://company' + str(i) + '.example/">Website</a>'
            '<ul><li class="category">Software development</li></ul>'
            + ('<div class="about"><p>' + name + ' builds accounting software for small shops in Egypt.</p></div>' if about else "")
            + '<p>Write to us: <a href="mailto:info@company' + str(i) + '.example">info@company' + str(i) + '.example</a></p>'
            "</body></html>")


def make_site():
    SITE.clear()
    SITE["https://dir.example/companies"] = list_page([(1, "Acme Soft"), (2, "Nile Code"), (3, "Delta Apps")])
    SITE["https://dir.example/companies?page=2"] = list_page([(4, "Giza Data"), (5, "Sphinx Systems")])
    SITE["https://dir.example/companies?page=3"] = list_page([])
    for i, name in [(1, "Acme Soft"), (2, "Nile Code"), (3, "Delta Apps"), (4, "Giza Data"), (5, "Sphinx Systems"),
                    (6, "Pharaoh Pay"), (7, "Lotus Labs")]:
        SITE["https://dir.example/company/" + str(i)] = company_page(i, name, about=(i != 2))


class FakeClient:
    calls = 0
    fail_once = set()          # URLs that time out the first time they are asked for
    timeouts = []
    fetched = []

    async def fetch(self, url, params=None, wait_selector=None, use_browser=False, timeout=None):
        if params:
            url = url + "?" + "&".join(k + "=" + str(v) for k, v in params.items())
        FakeClient.calls += 1
        FakeClient.timeouts.append(timeout)
        FakeClient.fetched.append(url)
        if url in FakeClient.fail_once:
            FakeClient.fail_once.discard(url)
            return {"url": url, "status": 0, "html": "", "blocked": False, "error": "curl: (28) timed out", "via": "fake"}
        html = SITE.get(url)
        if html is None:
            return {"url": url, "status": 404, "html": "", "blocked": False, "error": "", "via": "fake"}
        return {"url": url, "status": 200, "html": html, "blocked": False, "error": "", "via": "fake"}


robots.allowed = lambda url: True
robots.crawl_delay = lambda url: 0


def run(source_id, **kw):
    spec = sources.load_sources()[source_id]
    return asyncio.run(runner.run_web_source(source_id, spec, client=FakeClient(), **kw))


with open(config.SOURCES_FILE, "w", encoding="utf-8") as f:
    f.write("listed_test:\n  title: a web source written by a person\n  kind: web\n  urls: [\"https://x.example\"]\n"
            "  extract: {mode: selectors, item_selector: tr, fields: {name: td::text}}\n")
make_site()

# ---------------------------------------------------------------- 1. save_rules: the checks every agent goes through
LIST_RULES = {"mode": "selectors", "item_selector": "div.company-card",
              "fields": {"company_name": "h3::text", "city": "span.city::text",
                         "detail_url": {"css": "a.more::attr(href)", "absolute": True}},
              "required": ["company_name"]}
DETAIL = {"link_field": "detail_url",
          "fields": {"phone": {"css": "a.tel::attr(href)", "regex": "tel:(.+)"},
                     "website": {"css": "a.site::attr(href)", "absolute": True},
                     "industry": "li.category::text", "description": "div.about p::text",
                     "city": "span.never-there::text"}}
ARGS = dict(urls_json=json.dumps(["https://dir.example/companies"]),
            pagination_json=json.dumps({"param": "page", "first": 1, "step": 1, "max_pages": 50, "skip_first_param": True}),
            contract="company", country="EG", dedupe_key="detail_url", title="Example directory", signal="existence, phone")

bad = dict(LIST_RULES, fields=dict(LIST_RULES["fields"], company_title="h2::text"))
check("not a company contract field" in tools.save_rules("dir_example", json.dumps(bad), detail_json=json.dumps(DETAIL), **ARGS)
      .get("error", ""), "save_rules refuses a field that is not in the company contract")
check("link_field" in tools.save_rules("dir_example", json.dumps(LIST_RULES), detail_json=json.dumps(dict(DETAIL, link_field="nope")),
                                       **ARGS).get("error", ""), "save_rules refuses a detail link_field the list rules do not have")
check("error" in tools.save_rules("listed_test", json.dumps(LIST_RULES), contract="company"),
      "save_rules refuses contract rules without a country")
check("error" in tools.save_rules("team_x", json.dumps(LIST_RULES), **ARGS), "team_ names are kept for team submissions")
saved = tools.save_rules("dir_example", json.dumps(LIST_RULES), detail_json=json.dumps(DETAIL), **ARGS)
check(saved.get("saved") == "dir_example" and saved["approved"] is False, "valid rules saved, not approved -> " + str(saved))
spec = sources.load_sources()["dir_example"]
check(spec["gate"] is True and sources.trial_only(spec), "a contract source is gated and trial-only until approved")
with open(config.SOURCES_FILE, encoding="utf-8") as f:
    check("dir_example" not in f.read(), "sources.yaml (written by people) is never changed")
check("approve" not in agent_tools.ROLE_TOOLS["scraper"], "approving is not an agent tool")

# ---------------------------------------------------------------- 2. test_detail on one saved company page
sha = storage.save_snapshot(tools.PROBE_SOURCE, "https://dir.example/company/1", SITE["https://dir.example/company/1"])
td = tools.test_detail(sha, "https://dir.example/company/1", json.dumps(DETAIL["fields"]))
check(td["found"].get("phone") == "+20 2 1234 5611" and td["found"].get("industry") == "Software development"
      and td["empty_fields"] == ["city"], "test_detail reads the company page fields -> " + str(td))

# ---------------------------------------------------------------- 3. trial run: list pages + company pages
r = run("dir_example")
recs = storage.read_records("dir_example")
check(r["trial"]["details_per_page"] == 2, "trial run caps company pages per list page")
check(r["pages_fetched"] == 3 and r["records_saved"] == 5, "pages and records -> " + str(r))
check(r["detail_pages_fetched"] == 4 and r["details_skipped_limit"] == 1, "2 company pages per list page in trial")
by = {x["company_name"]: x for x in recs}
check(by["Acme Soft"]["source_url"] == "https://dir.example/company/1" and by["Acme Soft"]["_detail_snapshot"],
      "source_url = the company page, which is saved as proof")
check(by["Delta Apps"]["source_url"] == "https://dir.example/companies" and "phone" not in by["Delta Apps"],
      "no company page opened -> source_url = the list page")
check(by["Acme Soft"]["city"] == "Cairo" and by["Acme Soft"]["phone"] == "+20 2 1234 5611",
      "company page fills empty fields only (card city kept)")
check(by["Acme Soft"]["country"] == "EG" and "country" in by["Acme Soft"]["_context_fields"],
      "country from the rules is marked as added by the harness")
check(r["health"]["status"].startswith("trial"), "health: trial runs are not compared")

# ---------------------------------------------------------------- 4. field coverage + hints
cov = tools.field_coverage("dir_example")
check(cov["fill"]["phone"] == 0.8 and cov["fill"]["email"] == 0.0, "coverage: phone 80%, email 0% -> " + str(cov["fill"]))
check("email" in cov["missing_no_rule"] and "mailto:" in cov["hints"]["email"]["html_near"],
      "coverage: email has no rule, hint points at the mailto: link in a saved company page")
check(cov["hints"]["email"]["snapshot_source"] == "dir_example", "hint says where to look (snapshot + source)")

# ---------------------------------------------------------------- 5. pipeline stage: verification on both pages + contract
with open(storage.records_path("dir_example"), "a", encoding="utf-8") as f:
    fake = dict(by["Nile Code"], company_name="Invented Co", detail_url="https://dir.example/company/99")
    f.write(json.dumps(fake, ensure_ascii=False) + "\n")
check("dir_example" not in pipeline.gated_sources(), "trial rules: the pipeline does not stage the source")
dry = tools.verify_source("dir_example")
check(dry.get("dry_run") and dry["passed"] == 5 and dry["rejected"] == 1
      and not os.path.exists(os.path.join(config.STAGED_DIR, "dir_example")),
      "verify on trial rows: 5 pass, the invented one fails, nothing staged -> " + str({k: dry.get(k) for k in ("passed", "rejected")}))
check("error" in tools.approve("listed_test"), "approve refuses a source without agent rules")
ap = tools.approve("dir_example")
check(ap.get("approved") is True and ap["baseline"]["records_per_page"] > 0, "a person approves: full runs allowed, baseline saved")
check("dir_example" in pipeline.gated_sources(), "approved: the pipeline picks up the agent contract source")
st = pipeline.stage_source("dir_example", sources.load_sources()["dir_example"])
check(st["staged"] == 5 and st["rejected"] == 1, "stage: 5 staged, the invented record rejected -> " + str(st))
staged_dir = os.path.join(config.STAGED_DIR, "dir_example")
staged = [json.loads(x) for name in os.listdir(staged_dir) if name.endswith(".jsonl")
          for x in open(os.path.join(staged_dir, name), encoding="utf-8")]
acme = [x for x in staged if x["company_name"] == "Acme Soft"][0]
check(acme["phone"] == "+20212345611" and acme["domain"] == "company1.example" and "detail_url" not in acme,
      "contract cleaning: phone E.164, website -> domain, helper fields dropped -> " + str({k: acme.get(k) for k in ("phone", "domain")}))
check(acme["source_url"] == "https://dir.example/company/1" and acme["_detail_snapshot"], "source_url and proof kept")

# ---------------------------------------------------------------- 6. warehouse
build.main()
db = duckdb.connect(config.WAREHOUSE_PATH, read_only=True)
lv = dict(db.execute("SELECT company_name, data_level FROM analytics.companies").fetchall())
src = dict(db.execute("SELECT r.name, s.source_url FROM analytics.company_sources s JOIN clean.company_records r "
                      "USING (source, source_record_id) WHERE s.source = 'dir_example'").fetchall())
db.close()
check(len(lv) == 5 and lv["Acme Soft"] == "gold" and lv["Nile Code"] == "silver" and lv["Delta Apps"] == "bronze",
      "warehouse: levels from the data (description -> gold, no description -> silver, card only -> bronze) -> " + str(lv))
check(src["Acme Soft"] == "https://dir.example/company/1" and src["Delta Apps"] == "https://dir.example/companies",
      "analytics.company_sources keeps each record's source_url")

# ---------------------------------------------------------------- 6b. company pages built from an id (sites that load by script)
from harness import runner
lr = {"fields": {"company_name": "h3::text", "source_record_id": "::attr(data-id)"}}
check(sources.check_detail({"url_template": "https://x.example/data/{source_record_id}", "fields": {"phone": "a"}}, lr) == [],
      "url_template built from a list field is accepted")
check(sources.check_detail({"url_template": "https://x.example/data/{nope}", "fields": {"phone": "a"}}, lr) != []
      and sources.check_detail({"url_template": "https://x/{source_record_id}", "link_field": "company_name",
                                "fields": {"phone": "a"}}, lr) != [],
      "url_template refuses unknown parts, and link_field + url_template together")
check(runner.detail_link({"url_template": "https://x.example/data/{source_record_id}"}, {"source_record_id": " 11 40"})
      == "https://x.example/data/11%2040"
      and runner.detail_link({"url_template": "https://x.example/data/{source_record_id}"}, {}) is None,
      "url_template fills the id (URL-encoded); no id -> no company page")

# ---------------------------------------------------------------- 7. full runs; the site changes
# two new companies at the top of page 1 (paging stops at the first page with nothing new)
SITE["https://dir.example/companies"] = list_page([(6, "Pharaoh Pay"), (7, "Lotus Labs"), (1, "Acme Soft"),
                                                   (2, "Nile Code"), (3, "Delta Apps")])
r2 = run("dir_example")
check("trial" not in r2 and r2["records_saved"] == 2 and r2["health"]["status"] == "ok",
      "approved run: no trial caps, new companies only, healthy -> " + str(r2["health"]))
CARD = "biz-card"                                   # the site was redesigned
make_site()
r3 = run("dir_example")
check(r3["health"]["status"] == "needs_repair" and health.is_flagged("dir_example"),
      "site changed -> needs_repair -> " + str(r3["health"]))
r4 = run("dir_example")
check("refused" in r4 and r4["pages_fetched"] == 0, "a source that needs repair is not run")
check(tools.source_health("dir_example")["status"] == "needs_repair", "source_health shows it")

# ---------------------------------------------------------------- 8. repair: fixed rules, trial, approve
fixed = dict(LIST_RULES, item_selector="div.biz-card")
check(tools.save_rules("dir_example", json.dumps(fixed), detail_json=json.dumps(DETAIL), **ARGS)["approved"] is False,
      "fixed rules need a new approval")
r5 = run("dir_example")
check(r5.get("trial") and r5["records_extracted"] > 0, "trial run with the fixed rules works")
check(tools.approve("dir_example")["approved"] and not health.is_flagged("dir_example"), "approved again: flag cleared")

# ---------------------------------------------------------------- 9. faster, more: site timeout, retries, start_page
CARD = "company-card"                               # the repaired site
make_site()
check("error" in tools.save_rules("dir_more", json.dumps(LIST_RULES), detail_json=json.dumps(DETAIL), timeout=2, **ARGS),
      "save_rules refuses a timeout under 5 seconds")
tools.save_rules("dir_more", json.dumps(LIST_RULES), detail_json=json.dumps(DETAIL), timeout=10, **ARGS)
check(sources.load_sources()["dir_more"]["timeout"] == 10, "a per-site timeout is saved with the rules")
FakeClient.fail_once = {"https://dir.example/companies", "https://dir.example/company/1"}
FakeClient.timeouts = []
r6 = run("dir_more")
acme = [x for x in storage.read_records("dir_more") if x.get("company_name") == "Acme Soft"]
check(r6["records_saved"] == 5 and r6.get("list_retries") == 1 and r6.get("detail_retry_ok") == 1
      and acme and acme[0].get("phone") and set(FakeClient.timeouts) == {10},
      "a list page and a company page that time out once are retried and collected; the site timeout is used -> "
      + str({k: r6.get(k) for k in ("records_saved", "list_retries", "detail_retries", "detail_retry_ok")}))
SITE["https://dir.example/companies?page=3"] = list_page([(6, "Pharaoh Pay"), (7, "Lotus Labs")])
SITE["https://dir.example/companies?page=4"] = list_page([])
r7 = run("dir_more")
check(r7["records_saved"] == 0 and r7["empty_pages"] == 1, "a rerun stops at page 1: nothing new there")
FakeClient.fetched = []
r8 = run("dir_more", start_page=3)
check(r8["records_saved"] == 2 and FakeClient.fetched[0] == "https://dir.example/companies?page=3",
      "start_page=3 continues after the pages already collected -> " + str(r8["records_saved"]))

print("\nALL PASSED" if not FAIL else "\nFAILED: " + str(len(FAIL)), "  (temp folder: " + TMP + ")")
sys.exit(1 if FAIL else 0)
