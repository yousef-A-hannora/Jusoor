"""
Yello business directories (one network, one page layout, one site per country):

    AE  https://www.yello.ae           ~224,000 companies
    EG  https://www.egyptyello.com     ~108,000 companies
    KW  https://www.kuwaityello.com    ~ 75,600 companies
    SA  https://www.saudiayp.com       answers 403 to our bot -> reported as blocked, not collected

How the crawl works (honest mode, make_request only, our own User-Agent):
  /browse-business-cities            -> every /location/<city> page
  /location/<city>[/N]               -> 20 companies per page; the last page number is
                                        the highest /location/<city>/N link on page 1
  Each company card gives: id (data-cmpid), name, profile link, address, tagline,
  phone, founded year, map position, verified badge.
  Companies are deduplicated by id inside each site.

robots.txt: "/location/" is allowed for every user agent; the Crawl-delay 10 line is only
for a named list of bots (Yandex, GPTBot ...), not for "*". We still wait between requests
(JUSOOR_DELAY, default 2 s) and fetch one page at a time per site.

Proof: the saved snapshot of each page is the #listings block only (scripts and ads
removed), so verify can ground every value while staying inside the data budget.

Progress: data/reports/yello_<cc>_done.txt has one "<city>|<page>" line per finished page,
so a stopped crawl resumes where it stopped (rescan=true starts over).
"""

import os
import re

from scrapling.parser import Selector

from harness import config
from harness import extract
from harness import robots
from harness import storage
from harness.scrapling_mcp import ScraplingClient

SITES = {
    "AE": "https://www.yello.ae",
    "EG": "https://www.egyptyello.com",
    "KW": "https://www.kuwaityello.com",
    "SA": "https://www.saudiayp.com",
}

# A real block page (Cloudflare's passive "jsd" script on normal pages is not a block)
BLOCK_MARKERS = ["<title>just a moment", "attention required! | cloudflare", "cf-chl-", "cf-challenge"]


def source_id(country):
    return "yello_" + country.lower()


def done_path(country):
    return os.path.join(config.REPORT_DIR, "yello_" + country.lower() + "_done.txt")


def load_done(country):
    path = done_path(country)
    if not os.path.exists(path):
        return set()
    with open(path, encoding="utf-8") as f:
        return set(line.strip() for line in f if line.strip())


def mark_done(country, key):
    os.makedirs(config.REPORT_DIR, exist_ok=True)
    with open(done_path(country), "a", encoding="utf-8") as f:
        f.write(key + "\n")


def is_blocked(page):
    if page["status"] in (401, 403, 429, 503):
        return True
    lower = page["html"][:30000].lower()
    return any(marker in lower for marker in BLOCK_MARKERS)


def city_slugs(html):
    slugs = []
    for slug in re.findall(r'href="/location/([^"/:?#]+)"', html):
        if slug not in slugs:
            slugs.append(slug)
    return slugs


def last_page(html, slug):
    best = 1
    for number in re.findall(r'href="/location/' + re.escape(slug) + r'/(\d+)"', html):
        best = max(best, int(number))
    return best


def listings_fragment(html):
    """The #listings block without scripts, styles and ads (this is what we keep as proof)."""
    page = Selector(content=html)
    found = page.css("#listings")
    fragment = str(found[0].html_content) if found else html
    fragment = re.sub(r"<script\b.*?</script>", "", fragment, flags=re.S | re.I)
    fragment = re.sub(r"<style\b.*?</style>", "", fragment, flags=re.S | re.I)
    fragment = re.sub(r"<ins\b.*?</ins>", "", fragment, flags=re.S | re.I)
    fragment = re.sub(r"<svg\b.*?</svg>", "", fragment, flags=re.S | re.I)
    return "<html><body>" + fragment + "</body></html>"


def stat_value(card, icon):
    """Text of the listing_stats item that has a given icon (fa-phone, fa-calendar)."""
    for item in card.css(".listing_stats .s"):
        if item.css("i." + icon):
            return extract.clean_text(item.get_all_text(separator=" ", strip=True))
    return ""


def parse_cards(html, page_url, country, city_slug):
    page = Selector(content=html, url=page_url)
    records = []
    for card in page.css("div.company[data-cmpid]"):
        link = card.css("h3 a")
        if not link:
            continue
        name = extract.clean_text(link[0].get_all_text(separator=" ", strip=True))
        address_node = card.css(".address")
        address = extract.clean_text(address_node[0].get_all_text(separator=" ", strip=True)) if address_node else ""
        tagline_node = card.css(".tagline")
        tagline = extract.clean_text(tagline_node[0].get_all_text(separator=" ", strip=True)) if tagline_node else ""
        phone = stat_value(card, "fa-phone")
        founded = stat_value(card, "fa-calendar")
        marker = card.css(".mapmarker")
        lat = marker[0].attrib.get("data-ltd", "") if marker else ""
        lon = marker[0].attrib.get("data-lng", "") if marker else ""
        records.append({
            "company_id": card.attrib.get("data-cmpid", ""),
            "company_name": name,
            "link": page.urljoin(link[0].attrib.get("href", "")),
            "address": address,
            "tagline": tagline,
            "phone": phone if len(re.sub(r"\D", "", phone)) >= 6 else "",
            "founded": founded if re.fullmatch(r"(1[89]|20)\d\d", founded) else "",
            "lat": lat,
            "lon": lon,
            "verified": bool(card.css(".listing_badges .fa-check-circle")),
            "city_slug": city_slug,
            "country": country,
        })
    return records


async def fetch_ok(client, url, summary):
    if not robots.allowed(url):
        summary["robots_disallowed"].append(url)
        return None
    page = await client.fetch(url)
    summary["pages_fetched"] = summary["pages_fetched"] + 1
    if page["error"] or page["status"] != 200 or page["html"] == "" or is_blocked(page):
        summary["failed"].append(url + " (status " + str(page["status"]) + ")")
        return None
    return page


async def run_async(country="AE", max_cities=None, max_pages_per_city=None, rescan=False, stop_after_failures=20):
    country = country.upper()
    source = source_id(country)
    base = SITES[country]
    summary = {"source": source, "site": base, "cities_total": 0, "pages_fetched": 0, "pages_done": 0,
               "records_seen": 0, "records_saved": 0, "failed": [], "robots_disallowed": [], "errors": [],
               "blocked": False}

    done = set() if rescan else load_done(country)
    seen = set()
    for old in storage.read_records(source):
        seen.add(old.get("company_id"))

    async with ScraplingClient() as client:
        index = await fetch_ok(client, base + "/browse-business-cities", summary)
        if index is None:
            summary["blocked"] = True
            summary["note"] = "the site refused the city index; stopped (we never try to get past a block)"
            return summary
        slugs = city_slugs(index["html"])
        summary["cities_total"] = len(slugs)
        if max_cities is not None:
            slugs = slugs[:max_cities]

        failures_in_row = 0
        for slug in slugs:
            if slug + "|all" in done:
                continue
            first_url = base + "/location/" + slug
            first = await fetch_ok(client, first_url, summary)
            if first is None:
                failures_in_row = failures_in_row + 1
                if failures_in_row >= stop_after_failures:
                    summary["errors"].append("stopped: " + str(failures_in_row) + " failed pages in a row")
                    break
                continue
            last = last_page(first["html"], slug)
            if max_pages_per_city is not None:
                last = min(last, max_pages_per_city)

            city_complete = True
            for number in range(1, last + 1):
                key = slug + "|" + str(number)
                if key in done:
                    continue
                if number == 1:
                    page = first
                else:
                    page = await fetch_ok(client, first_url + "/" + str(number), summary)
                if page is None:
                    city_complete = False
                    if summary["failed"] and summary["failed"][-1] == first_url + "/" + str(number) + " (status 404)":
                        continue            # the site answers, it just does not have this page
                    failures_in_row = failures_in_row + 1
                    if failures_in_row >= stop_after_failures:
                        break
                    continue
                failures_in_row = 0
                records = parse_cards(page["html"], page["url"] or first_url, country, slug)
                summary["records_seen"] = summary["records_seen"] + len(records)
                new_records = []
                for record in records:
                    if record["company_id"] and record["company_id"] not in seen:
                        seen.add(record["company_id"])
                        new_records.append(record)
                try:
                    sha = storage.save_snapshot(source, page["url"] or first_url, listings_fragment(page["html"]))
                    saved = storage.save_records(source, new_records, page["url"] or first_url, sha, page["via"])
                except storage.BudgetExceeded as error:
                    summary["errors"].append(str(error))
                    return summary
                summary["records_saved"] = summary["records_saved"] + saved
                summary["pages_done"] = summary["pages_done"] + 1
                mark_done(country, key)

            if failures_in_row >= stop_after_failures:
                summary["errors"].append("stopped: " + str(failures_in_row) + " failed pages in a row")
                break
            if city_complete and max_pages_per_city is None:
                mark_done(country, slug + "|all")

    summary["failed"] = summary["failed"][:50]
    return summary


def repair_phones(country):
    """Re-read the phone of records that have none from their saved snapshot
    (fixes records collected before the spaced-phone bug fix). Returns counts.
    One-off tool from before the insert pipeline: it rewrites data/raw, which loses rows if the
    crawler is appending at the same time, so it refuses to run on a gated source."""
    source = source_id(country.upper())
    from harness import pipeline
    if source in pipeline.gated_sources():
        return {"source": source, "refused": "gated source: raw files are never rewritten; "
                "rows are checked by python -m harness.pipeline stage"}
    records = storage.read_records(source)
    cache = {}
    fixed = 0
    for record in records:
        if record.get("phone"):
            continue
        sha = record.get("_snapshot", "")
        if sha not in cache:
            html = storage.read_snapshot(source, sha)
            cards = {}
            if html:
                for card in parse_cards(html, record.get("_url", ""), country.upper(), record.get("city_slug", "")):
                    cards[card["company_id"]] = card
            cache[sha] = cards
        card = cache[sha].get(record.get("company_id"))
        if card and card["phone"]:
            record["phone"] = card["phone"]
            fixed = fixed + 1
    if fixed:
        storage.rewrite_records(source, records)
    return {"source": source, "records": len(records), "phones_fixed": fixed}
