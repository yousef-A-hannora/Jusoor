"""
Yellow Pages Egypt (yellowpages.com.eg): every company in the Arabic directory.

The site is a category tree, not a flat list:
  /ar/related-categories[/pN]  ~720 categories, 20 per page, last page /p36
  /ar/category/<slug>[/pN]     companies, ~20 per page, last page in .last-page

A company appears under several categories, so records are deduplicated by
the company id inside the profile URL (data-company-id on .item-action-btns).

Progress is kept in data/reports/yellowpages_done.txt (one category URL per
line): a rerun skips finished categories, so the crawl can be stopped and
resumed. Pass rescan=true to start over.

run_async(max_categories=None, max_pages_per_category=None,
          order="asc", rescan=False)
  order: "asc" = small categories first (broad coverage fast),
         "desc" = biggest categories first, "index" = directory order.
"""

import json
import os
import re

from scrapling.parser import Selector

from harness import config
from harness import extract
from harness import robots
from harness import storage
from harness.scrapling_mcp import ScraplingClient

SOURCE = "yellowpages_eg"
INDEX = "https://yellowpages.com.eg/ar/related-categories"
DONE_FILE = os.path.join(config.REPORT_DIR, "yellowpages_done.txt")

RULES = {
    "mode": "selectors",
    "item_selector": ".item-row:not(.search-ads)",
    "fields": {
        "company_name": "a.item-title::text",
        "link": {"css": "a.item-title::attr(href)", "absolute": True},
        "company_id": ".item-action-btns::attr(data-company-id)",
        "address": {"css": ".address-text"},
        "website": "a.website::attr(href)",
        "whatsapp": {"css": "a.whatsAppLink::attr(href)", "absolute": True},
        "description": ".item-aboutUs a::text",
    },
    "required": ["company_name", "company_id"],
}


def load_done():
    if not os.path.exists(DONE_FILE):
        return set()
    with open(DONE_FILE, encoding="utf-8") as f:
        return set(line.strip() for line in f if line.strip())


def mark_done(category_url):
    os.makedirs(config.REPORT_DIR, exist_ok=True)
    with open(DONE_FILE, "a", encoding="utf-8") as f:
        f.write(category_url + "\n")


def category_links(html, page_url):
    """All /ar/category/<slug> links on an index page -> {url: (name, count)}."""
    page = Selector(content=html, url=page_url)
    found = {}
    for link in page.css("a[href*='/ar/category/']"):
        href = page.urljoin(link.attrib.get("href") or "")
        href = href.split("?")[0].rstrip("/")
        text = extract.clean_text(link.get_all_text(separator=" ", strip=True))
        match = re.match(r"^(.*?)\s*\((\d+)\)\s*$", text)
        name, count = (match.group(1), int(match.group(2))) if match else (text, 0)
        found[href] = (name, count)
    return found


def last_page_number(html, page_url):
    # The pagination partial puts class "last-page" on BOTH the first-page
    # button (/p1) and the real last-page button (/pNNN); take the max.
    page = Selector(content=html, url=page_url)
    best = 1
    for href in page.css(".last-page::attr(href)"):
        match = re.search(r"/p(\d+)", str(href))
        if match:
            best = max(best, int(match.group(1)))
    return best


async def collect_categories(client):
    """Walk /ar/related-categories pages until no new category links appear."""
    categories = {}
    page_number = 1
    while True:
        url = INDEX if page_number == 1 else INDEX + "/p" + str(page_number)
        page = await client.fetch(url, use_browser=True)
        if page["error"] or page["blocked"] or page["status"] != 200 or page["html"] == "":
            break
        found = category_links(page["html"], page["url"])
        new = sum(1 for key in found if key not in categories)
        categories.update(found)
        last = last_page_number(page["html"], page["url"])
        if page_number >= last or new == 0:
            break
        page_number = page_number + 1
    return categories


async def collect_category(client, category_url, category_name, max_pages, seen, summary):
    """Fetch every page of one category. Returns True when the category is done."""
    base_ok = robots.allowed(category_url)
    if not base_ok:
        summary["robots_disallowed"].append(category_url)
        return True

    page = await client.fetch(category_url, use_browser=True)
    summary["pages_fetched"] = summary["pages_fetched"] + 1
    if page["error"]:
        summary["errors"].append(category_url + " -> " + page["error"][:200])
        return False
    if page["blocked"] or page["status"] != 200 or page["html"] == "":
        summary["blocked"].append(category_url + " (status " + str(page["status"]) + ")")
        return False

    last = last_page_number(page["html"], page["url"])
    if max_pages is not None:
        last = min(last, max_pages)
    pages = [category_url] + [category_url + "/p" + str(n) for n in range(2, last + 1)]

    for index, url in enumerate(pages):
        if index > 0:
            page = await client.fetch(url, use_browser=True)
            summary["pages_fetched"] = summary["pages_fetched"] + 1
            if page["error"]:
                summary["errors"].append(url + " -> " + page["error"][:200])
                return False
            if page["blocked"] or page["status"] != 200 or page["html"] == "":
                summary["blocked"].append(url + " (status " + str(page["status"]) + ")")
                return False

        records = extract.extract(page["html"], page["url"], RULES)
        new_records = []
        for record in records:
            record["category"] = category_name
            if record["company_id"] in seen:
                continue
            seen.add(record["company_id"])
            new_records.append(record)

        try:
            sha = storage.save_snapshot(SOURCE, page["url"], page["html"])
            saved = storage.save_records(SOURCE, new_records, page["url"], sha, page["via"])
        except storage.BudgetExceeded as error:
            summary["errors"].append(str(error))
            return False
        summary["records_saved"] = summary["records_saved"] + saved
        summary["records_seen"] = summary["records_seen"] + len(records)
    return True


async def run_async(max_categories=None, max_pages_per_category=None, order="asc", rescan=False):
    summary = {
        "source": SOURCE,
        "categories_total": 0,
        "categories_done": 0,
        "pages_fetched": 0,
        "records_seen": 0,
        "records_saved": 0,
        "blocked": [],
        "robots_disallowed": [],
        "errors": [],
    }

    done = set() if rescan else load_done()
    seen = set()
    for old in storage.read_records(SOURCE):
        if old.get("company_id"):
            seen.add(old["company_id"])

    async with ScraplingClient() as client:
        categories = await collect_categories(client)
        summary["categories_total"] = len(categories)

        items = []
        for url, (name, count) in categories.items():
            if url not in done:
                items.append((count, url, name))
        if order == "desc":
            items.sort(key=lambda item: -item[0])
        elif order == "asc":
            items.sort(key=lambda item: item[0])
        # order == "index": dict insertion order = directory order

        if max_categories is not None:
            items = items[:max_categories]

        stopped = False
        for count, url, name in items:
            blocked_before = len(summary["blocked"])
            finished = await collect_category(client, url, name, max_pages_per_category, seen, summary)
            if finished:
                mark_done(url)
                summary["categories_done"] = summary["categories_done"] + 1
            if len(summary["blocked"]) > blocked_before:
                summary["stopped"] = "blocked (403/challenge); rerun later to resume"
                break
            if any("budget" in error.lower() for error in summary["errors"]):
                summary["stopped"] = "data budget reached"
                break

    summary["collected_at"] = storage.now_utc()
    os.makedirs(config.REPORT_DIR, exist_ok=True)
    with open(os.path.join(config.REPORT_DIR, "yellowpages_run.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)
    return summary
