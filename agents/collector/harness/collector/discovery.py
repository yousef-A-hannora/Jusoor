"""Find new sites: SearXNG (self-hosted), the Common Crawl index, and the rule sources already written.
New domains (not already a company in core.companies) become crawl.sites with their home page queued.
Search engines that block SearXNG are left suspended by SearXNG; we never get around a block.

Queries never run out. In order: the base category queries (categories.yaml); then the keyword dictionary
(keywords.yaml, 20,000+ specific keywords such as "مصنع بوليمر" or "timber trader") with each country, then with
each city; then queries older than JUSOOR_REQUERY_DAYS days again. A query that brings new sites also gets its
next result pages. A pass that finds few new sites keeps searching (up to 4 x max_queries) instead of stopping."""

import json
import os
import re
import time
import urllib.parse
import urllib.request

from collections import deque
from itertools import zip_longest

import yaml

from harness import config, ingest, sources
from harness.collector import control, frontier
from harness.runner import expand_urls
from shared import search_health

HERE = os.path.dirname(os.path.abspath(__file__))
CATEGORIES_FILE = os.path.join(HERE, "categories.yaml")
KEYWORDS_FILE = os.path.join(HERE, "keywords.yaml")
SEARXNG_URL = os.environ.get("JUSOOR_SEARXNG_URL", "http://127.0.0.1:8888")
CC_COLLINFO = "https://index.commoncrawl.org/collinfo.json"
SEARCH_PAUSE = float(os.environ.get("JUSOOR_SEARCH_PAUSE", "4"))
REQUERY_DAYS = float(os.environ.get("JUSOOR_REQUERY_DAYS", "14"))
DEEP_PAGES = 3          # a productive query also gets result pages 2 and 3
DEEP_MIN_NEW = 3        # "productive": this many new sites from one result page
MIN_NEW = 10            # a pass keeps searching past max_queries until it found this many new sites
ENGINE_FAILS_STOP = 5   # this many answers in a row with every engine unresponsive: end the pass (no hammering)
UNRELATED_STOP = 10     # this many answers in a row without one useful result: the engine sends unrelated pages (a good one: 7 in 100)
UNRELATED_STOPPED = "stopped: unrelated results " + str(UNRELATED_STOP) + " times in a row"

# Big sites that are never a company's own site or a directory of companies we want.
SKIP_HOSTS = {
    "google.com", "youtube.com", "wikipedia.org", "amazon.com", "amazon.ae", "amazon.sa", "amazon.eg", "noon.com",
    "apple.com", "microsoft.com", "bing.com", "duckduckgo.com", "yahoo.com", "reddit.com", "quora.com",
    "pinterest.com", "tiktok.com", "x.com", "twitter.com", "facebook.com", "instagram.com", "linkedin.com",
    "github.com", "medium.com", "wordpress.com", "blogspot.com", "tripadvisor.com", "booking.com", "glassdoor.com",
    "indeed.com", "bayt.com", "wuzzuf.net", "olx.com.eg", "dubizzle.com", "opensooq.com", "zawya.com",
    "mapquest.com", "waze.com", "yelp.com", "trustpilot.com", "archive.org", "commoncrawl.org",
}
NOT_COMPANY_LABELS = {"gov", "edu", "mil", "ac", "int"}     # government, universities: not companies
TLD_COUNTRY = {"eg": "EG", "sa": "SA", "ae": "AE", "kw": "KW"}


def load_categories():
    with open(CATEGORIES_FILE, encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def build_queries(categories, countries):
    """One English and one Arabic query per category x city."""
    queries = []
    for code, place in countries.items():
        for category in categories:
            for city in place["cities_en"]:
                queries.append({"query": category["en"] + " " + city + " " + place["en"], "country": code,
                                "category": category["id"]})
            for city in place["cities_ar"]:
                queries.append({"query": category["ar"] + " " + city, "country": code, "category": category["id"]})
    return queries


def load_keywords():
    with open(KEYWORDS_FILE, encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def keywords(dictionary):
    """Unique {keyword, lang, category}: Arabic "<form> <term>", English "<term> <form>".
    Order spreads the search: per category form by form, Arabic and English alternating, then categories round-robin."""
    per_category = []
    for category in dictionary["categories"]:
        forms = dictionary["forms"][category["forms"]]
        lists = []
        for lang in ("ar", "en"):
            items = []
            for form in forms.get(lang, []):
                for term in category.get(lang, []):
                    items.append((form + " " + term if lang == "ar" else term + " " + form, term))
            lists.append([(k, lang, term) for k, term in items])
        merged = [item for items in zip_longest(*lists) for item in items if item]
        per_category.append([(k, lang, category["id"], term) for k, lang, term in merged])
    seen, out = set(), []
    for group in zip_longest(*per_category):
        for item in group:
            if item and item[0] not in seen:
                seen.add(item[0])
                out.append({"keyword": item[0], "lang": item[1], "category": item[2], "term": item[3]})
    return out


def keyword_queries(dictionary, kws=None):
    """Every keyword with each country name first, then with the first city of each country, the second city..."""
    kws = kws if kws is not None else keywords(dictionary)
    places = dictionary["places"]
    levels = 1 + max(len(place["cities"]) for place in places.values())
    for level in range(levels):
        for kw in kws:
            index = 1 if kw["lang"] == "ar" else 0
            for code, place in places.items():
                if level == 0:
                    where = place["name"][index]
                elif level - 1 < len(place["cities"]):
                    where = place["cities"][level - 1][index]
                else:
                    continue
                yield {"query": kw["keyword"] + " " + where, "country": code, "category": kw["category"],
                       "term": kw.get("term")}


def host_of(url):
    host = ingest.clean_host(url)
    return host


def country_of(host):
    """Country from the domain ending (.eg, .com.sa ...), None for .com and others."""
    if not host:
        return None
    return TLD_COUNTRY.get(host.rsplit(".", 1)[-1])


def wanted_host(host):
    if not host or not ingest.is_company_host(host):
        return False
    labels = host.split(".")
    for i in range(len(labels) - 1):
        if ".".join(labels[i:]) in SKIP_HOSTS:
            return False
    return not any(label in NOT_COMPANY_LABELS for label in labels[1:])


def http_json(url, timeout=30):
    """SearXNG (http://searxng:8080, inside our network) and Common Crawl: addresses from our settings, never from a page."""
    if urllib.parse.urlparse(url).scheme not in ("http", "https"):
        raise ValueError("Unsupported URL scheme")
    request = urllib.request.Request(url, headers={"User-Agent": config.USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read(10 * 1024 * 1024).decode("utf-8", errors="replace")


ARABIC_FOLD = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ة": "ه", "ى": "ي"})


def fold(text):
    text = (text or "").lower().translate(ARABIC_FOLD)
    return " ".join(w[2:] if w.startswith("ال") and len(w) > 4 else w for w in text.split())


def term_words(term):
    """Words of a trade term that a relevant result must mention (one is enough)."""
    return [w for w in fold(term).replace("-", " ").split() if len(w) >= 3 and w not in {"and", "for"}]


def relevant(result, words):
    if not words:
        return True
    text = fold(" ".join([result.get("title") or "", result.get("content") or "",
                          urllib.parse.unquote(result.get("url") or "")]))
    for w in words:
        if w.isascii():
            # English: a whole word or its plural ("iron" must not match "environment")
            if re.search(r"(?<![a-z0-9])" + re.escape(w) + r"(s|es)?(?![a-z0-9])", text):
                return True
        elif w in text:              # Arabic: prefixes such as لل / و / ب stick to the word
            return True
    return False


def searxng_search(query, page=1, base=None, term=None):
    """(result URLs, error). error: "no answer" when SearXNG is not reachable, "engines unresponsive" when nothing
    came back because the search engines refused or timed out (the query is retried in a later pass)."""
    params = {"q": query, "format": "json"}
    if page > 1:
        params["pageno"] = page
    url = (base or SEARXNG_URL).rstrip("/") + "/search?" + urllib.parse.urlencode(params)
    try:
        data = json.loads(http_json(url, timeout=20))
    except Exception:
        return [], "no answer"
    results = [r for r in data.get("results", []) if r.get("url")]
    if not results and data.get("unresponsive_engines"):
        return [], "engines unresponsive"
    words = term_words(term) if term else []
    urls = [r["url"] for r in results if relevant(r, words)]
    return urls, None


def search_problem(base=None):
    """None when the search gives real answers, else why it must not be used (shared/search_health.py)."""
    return search_health.problem(base or SEARXNG_URL)


def searxng_up(base=None):
    return search_problem(base) is None


def latest_cc_index():
    data = json.loads(http_json(CC_COLLINFO))
    return data[0]["cdx-api"]


def commoncrawl(pattern, limit=200, url_regex=None, cdx_api=None):
    """URLs from the Common Crawl index matching a host pattern (e.g. '*.com.eg'), or None on error."""
    try:
        api = cdx_api or latest_cc_index()
        params = [("url", pattern), ("output", "json"), ("limit", str(limit)), ("fl", "url"),
                  ("filter", "status:200")]
        if url_regex:
            params.append(("filter", "~url:" + url_regex))
        body = http_json(api + "?" + urllib.parse.urlencode(params), timeout=90)
    except Exception:
        return None
    urls = []
    for line in body.splitlines():
        try:
            urls.append(json.loads(line)["url"])
        except (ValueError, KeyError):
            continue
    return urls


def log_query(conn, engine, query, country, category, results, error=None):
    conn.execute("""INSERT INTO discovery.queries (engine, query, country, category, results, error)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (engine, query) DO UPDATE SET results = EXCLUDED.results, error = EXCLUDED.error,
                    ran_at = now()""", (engine, query, country, category, results, error))


def query_done(conn, engine, query):
    return conn.execute("SELECT 1 FROM discovery.queries WHERE engine = %s AND query = %s AND error IS NULL",
                        (engine, query)).fetchone() is not None


def add_candidates(conn, urls, origin, country=None, category=None):
    """New domains -> discovery.candidates + crawl.sites + home page queued. Returns how many were new."""
    from harness.collector.pipeline import _is_opted_out

    added = 0
    for url in urls:
        host = host_of(url)
        if not wanted_host(host) or _is_opted_out(conn, host):
            continue
        known = conn.execute("SELECT 1 FROM core.companies WHERE domain = %s LIMIT 1", (host,)).fetchone()
        if known:
            continue
        row = conn.execute("""INSERT INTO discovery.candidates (domain, first_url, origin, country, category)
                              VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING domain""",
                           (host, url, origin, country_of(host) or country, category)).fetchone()
        if row is None:
            continue
        site_id = frontier.add_site(conn, host, "unknown", "active", origin, country_of(host) or country, category)
        scheme = "https" if not url.startswith("http://") else "http"
        frontier.enqueue(conn, site_id, scheme + "://" + urllib.parse.urlparse(url).netloc + "/", "home")
        added += 1
    return added


OPERATOR_PID_FILE = os.environ.get("JUSOOR_OPERATOR_PID_FILE",
                                   os.path.join(config.ROOT, "stats", "operator", "devin.pid"))


def operator_running(pid_file=None):
    """True while the Devin operator written in stats/operator/devin.pid is still running."""
    try:
        with open(pid_file or OPERATOR_PID_FILE, encoding="ascii") as handle:
            pid = int(handle.read().strip())
    except (OSError, ValueError):
        return False
    try:
        import psutil
        return psutil.pid_exists(pid) and "devin" in psutil.Process(pid).name().lower()
    except Exception:
        return False


def seed_rule_sources(conn, operator_busy=None):
    """Directories with written rules (contract: company, kind: web). Approved: full; not approved: trial pages.
    While the operator (Devin) works, a trial source not yet in crawl.sites waits: Devin may be running its trial
    itself, and one site must not get two crawlers at once."""
    ctrl = control.get(conn)
    focus_country = ctrl["target_country"] if ctrl["mode"] == "country_enrichment" else None
    busy = operator_running() if operator_busy is None else operator_busy
    count = 0
    for source_id, spec in sources.load_sources().items():
        if spec.get("kind") != "web" or spec.get("contract") != "company" or not spec.get("extract"):
            continue
        if focus_country and spec.get("country") and spec.get("country") != focus_country:
            continue
        targets = expand_urls(spec)
        if not targets:
            continue
        domain = frontier.domain_of(targets[0]["url"])
        status = "trial" if sources.trial_only(spec) else "approved"
        if status == "trial" and busy and conn.execute(
                "SELECT 1 FROM crawl.sites WHERE source_id = %s", (source_id,)).fetchone() is None:
            continue
        site_id = frontier.add_site(conn, domain, "directory", status, "rules:" + source_id, spec.get("country"),
                                    None, source_id)
        conn.execute("UPDATE crawl.sites SET status = %s, source_id = %s, kind = 'directory' WHERE site_id = %s",
                     (status, source_id, site_id))
        if spec.get("fetch") == "browser":
            frontier.set_needs_browser(conn, site_id)
        for target in targets:
            frontier.enqueue(conn, site_id, target["url"], "list", 0,
                             {"page": 0, "base": target["url"], "context": target["context"]})
            count += 1
    return count


def done_queries(conn):
    return {row["query"] for row in conn.execute(
        "SELECT query FROM discovery.queries WHERE engine = 'searxng' AND error IS NULL")}


def old_queries(conn, limit=500):
    """Page-1 queries last run more than REQUERY_DAYS ago, most productive first."""
    rows = conn.execute("""SELECT query, country, category FROM discovery.queries
                           WHERE engine = 'searxng' AND error IS NULL AND query NOT LIKE '%% #p%%'
                             AND ran_at < now() - make_interval(secs => %s)
                           ORDER BY results DESC NULLS LAST, ran_at LIMIT %s""", (REQUERY_DAYS * 86400, limit))
    for row in rows.fetchall():
        yield {"query": row["query"], "country": row["country"], "category": row["category"], "again": True}


def query_stream(conn, done):
    """Base queries, then the keyword dictionary, then old queries again. Skips what already ran.
    Honors admin focus mode (country_enrichment / category_enrichment) when set in work.agent_control."""
    ctrl = control.get(conn)
    focus_country = ctrl["target_country"] if ctrl["mode"] == "country_enrichment" else None
    focus_category = ctrl["target_category"] if ctrl["mode"] == "category_enrichment" else None

    def matches(q):
        if focus_country and q.get("country") != focus_country:
            return False
        if focus_category and q.get("category") != focus_category:
            return False
        return True

    cfg = load_categories()
    for q in build_queries(cfg["categories"], cfg["countries"]):
        if q["query"] not in done and matches(q):
            yield dict(q, tier="base")
    for q in keyword_queries(load_keywords()):
        if q["query"] not in done and matches(q):
            yield dict(q, tier="keywords")
    for q in old_queries(conn):           # up to 500 per pass; the next pass takes the next oldest
        if matches(q):
            yield dict(q, tier="again")


def search_pass(conn, max_queries, deadline=None, log=print, search=None, pause=None):
    """Run SearXNG queries until max_queries (more while fewer than MIN_NEW new sites, up to 4 x max_queries)."""
    search = search or searxng_search
    pause = SEARCH_PAUSE if pause is None else pause
    done = done_queries(conn)
    stream = query_stream(conn, done)
    deep = deque()
    out = {"searxng_new": 0, "searxng_queries": 0, "deep_pages": 0, "by_tier": {}}
    fails, useless = 0, []
    while out["searxng_queries"] < max_queries * 4:
        if out["searxng_queries"] >= max_queries and out["searxng_new"] >= MIN_NEW:
            break
        if deadline and time.time() > deadline:
            break
        if deep:
            q, page = deep.popleft()
        else:
            q = next(stream, None)
            if q is None:
                out["searxng"] = "no queries left"
                break
            page = 1
        key = q["query"] if page == 1 else q["query"] + " #p" + str(page)
        urls, error = search(q["query"], page, term=q.get("term"))
        log_query(conn, "searxng", key, q["country"], q["category"], len(urls), error)
        new = add_candidates(conn, urls, "searxng", q["country"], q["category"])
        out["searxng_new"] += new
        out["searxng_queries"] += 1
        tier = "deep" if page > 1 else q["tier"]
        out["by_tier"][tier] = out["by_tier"].get(tier, 0) + 1
        if page > 1:
            out["deep_pages"] += 1
        if new >= DEEP_MIN_NEW and page < DEEP_PAGES:
            deep.append((q, page + 1))
        if urls:
            useless.clear()
        elif not error:
            useless.append((key, q))
        if len(useless) >= UNRELATED_STOP:
            for lost, lq in useless:             # not done: they run again when the search works
                log_query(conn, "searxng", lost, lq["country"], lq["category"], 0, "unrelated results")
            out["searxng"] = UNRELATED_STOPPED
            log("discovery: the search engines send unrelated pages, pass ended")
            break
        fails = fails + 1 if error else 0
        if fails >= ENGINE_FAILS_STOP:
            out["searxng"] = "stopped: " + str(error) + " " + str(fails) + " times in a row"
            log("discovery: search engines not answering, pass ended (SearXNG suspends engines that refuse it)")
            break
        if pause:
            time.sleep(pause)
    out["last_query"] = key if out["searxng_queries"] else None
    return out


def run(conn, max_queries=20, cc_limit=200, deadline=None, log=print):
    """One discovery pass. Returns counts. deadline: time.time() value to stop at."""
    ctrl = control.get(conn, use_cache=False)
    if not ctrl["enabled"]:
        return {"paused": True, "rule_list_pages": 0, "searxng_new": 0, "commoncrawl_new": 0}
    focus_country = ctrl["target_country"] if ctrl["mode"] == "country_enrichment" else None
    focus_category = ctrl["target_category"] if ctrl["mode"] == "category_enrichment" else None

    summary = {"rule_list_pages": seed_rule_sources(conn), "searxng": "not reachable", "searxng_new": 0,
               "commoncrawl_new": 0}
    trouble = search_problem()
    control.set_problem(conn, trouble)
    if trouble is None:
        summary["searxng"] = "ok"
        summary.update(search_pass(conn, max_queries, deadline, log))
        if summary["searxng"] == UNRELATED_STOPPED:
            search_health.mark_broken(SEARXNG_URL, UNRELATED_STOPPED)
            control.set_problem(conn, UNRELATED_STOPPED)
    else:
        summary["searxng"] = trouble
        log("discovery: SearXNG at " + SEARXNG_URL + " is not used: " + trouble)
    if focus_category:
        return summary                    # Common Crawl domain scan is broad; skip it during targeted category mode
    try:
        api = latest_cc_index()
    except Exception as error:
        api = None
        summary["commoncrawl"] = "index list not reachable: " + str(error)[:120]
    if api:
        cc_by_country = {"EG": ("*.com.eg",), "SA": ("*.com.sa",), "AE": ("*.ae",), "KW": ("*.com.kw",)}
        patterns = cc_by_country.get(focus_country, ("*.com.eg", "*.com.sa", "*.ae", "*.com.kw"))
        for pattern in patterns:
            if deadline and time.time() > deadline:
                break
            query = pattern + " contact"
            if query_done(conn, "commoncrawl", query):
                continue
            urls = commoncrawl(pattern, cc_limit, ".*(contact|about).*", api)
            log_query(conn, "commoncrawl", query, focus_country, None, len(urls or []), None if urls is not None else "no answer")
            summary["commoncrawl_new"] += add_candidates(conn, urls or [], "commoncrawl", country=focus_country)
            time.sleep(SEARCH_PAUSE)
    return summary
