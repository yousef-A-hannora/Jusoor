"""
Runs a "web" source from sources.yaml through the Scrapling MCP server.

For every start URL (and every page of it):
  1. robots.txt check           (skip if not allowed)
  2. fetch with Scrapling MCP   (browser_fetch_once: stealthy browser for every page)
  3. stop if blocked            (403/429/challenge page: we never bypass)
  4. save the page snapshot     (proof for the reviewer)
  5. extract records            (rules from sources.yaml)
  6. drop records already seen  (dedupe_key), stop paging when nothing new
  7. company pages ("detail")   for each new record with a link: robots.txt check, fetch, save the page,
                                read the detail fields; a detail value only fills a field the card left empty
  8. save records with provenance: _url/_snapshot (list page), _detail_url/_detail_snapshot (company page),
                                source_url (the company page, else the list page)

Agent rules not approved by a person yet (harness/sources.py) run on a few trial pages only, and a
source marked needs_repair (harness/health.py) is not run in full until its rules are fixed and approved.
"""

import itertools
import time
from urllib.parse import quote, urlencode, urljoin

from harness import config
from harness import extract
from harness import health
from harness import robots
from harness import sources
from harness import storage
from harness.scrapling_mcp import ScraplingClient


def expand_urls(spec):
    urls_spec = spec["urls"]
    if isinstance(urls_spec, list):
        result = []
        for url in urls_spec:
            result.append({"url": url, "context": {}})
        return result

    template = urls_spec["template"]
    names = list(urls_spec["vars"].keys())
    value_lists = []
    for name in names:
        value_lists.append(urls_spec["vars"][name])

    result = []
    for combo in itertools.product(*value_lists):
        context = {}
        index = 0
        for name in names:
            context[name] = combo[index]
            index = index + 1
        result.append({"url": template.format(**context), "context": context})
    return result


def page_params(pagination, page_number):
    """page_number starts at 0. Returns the query params for that page."""
    if not pagination:
        return None
    value = pagination.get("first", 1) + page_number * pagination.get("step", 1)
    if page_number == 0 and pagination.get("skip_first_param", False):
        return None
    return {pagination["param"]: value}


def empty(value):
    return value in (None, "", [])


def detail_link(detail, record):
    """The company page of a record: its link field, or url_template filled from its list fields."""
    template = detail.get("url_template")
    if not template:
        return record.get(detail.get("link_field"))
    names = [part.split("}")[0] for part in template.split("{")[1:]]
    values = {}
    for name in names:
        value = record.get(name)
        if empty(value):
            return None
        values[name] = quote(str(value).strip(), safe="")
    return template.format(**values)


async def add_details(client, source_id, spec, records, page_url, summary, limit):
    """Open each record's company page and fill the fields the card left empty. Returns False when blocked."""
    detail = spec["detail"]
    use_browser = spec.get("fetch", "http") == "browser"
    done = 0
    failed = []
    for record in records:
        link = detail_link(detail, record)
        if empty(link) or not isinstance(link, str):
            continue
        if done >= limit:
            summary["details_skipped_limit"] += 1
            continue
        url = urljoin(page_url, link)
        if not robots.allowed(url):
            summary["robots_disallowed"].append(url)
            record["_detail_error"] = "robots.txt disallows the company page"
            continue
        done += 1
        page = await client.fetch(url, use_browser=use_browser, timeout=spec.get("timeout"))
        summary["detail_pages_fetched"] += 1
        if page["blocked"]:
            summary["blocked"].append(url + " (status " + str(page["status"]) + ")")
            record["_detail_error"] = "blocked"
            return False                     # we never bypass a block: stop the whole run
        if page["error"] or page["status"] != 200 or page["html"] == "":
            failed.append((record, url))
            continue
        fill_from_detail(source_id, detail, record, url, page)
    # a slow site often answers a moment later: try each failed company page once more (same polite delay)
    for record, url in failed:
        page = await client.fetch(url, use_browser=use_browser, timeout=spec.get("timeout"))
        summary["detail_pages_fetched"] += 1
        summary["detail_retries"] = summary.get("detail_retries", 0) + 1
        if page["blocked"]:
            summary["blocked"].append(url + " (status " + str(page["status"]) + ")")
            record["_detail_error"] = "blocked"
            return False
        if page["error"] or page["status"] != 200 or page["html"] == "":
            summary["detail_errors"] += 1
            record["_detail_error"] = (page["error"] or "status " + str(page["status"]))[:200]
            continue
        summary["detail_retry_ok"] = summary.get("detail_retry_ok", 0) + 1
        fill_from_detail(source_id, detail, record, url, page)
    return True


def fill_from_detail(source_id, detail, record, url, page):
    """Fill the fields the card left empty from the company page, and keep the page as proof."""
    found = extract.extract_detail(page["html"], url, detail["fields"])
    filled = []
    for name in found:
        if empty(record.get(name)):
            record[name] = found[name]
            filled.append(name)
    record["_detail_url"] = url
    record["_detail_snapshot"] = storage.save_snapshot(source_id, url, page["html"])
    record["_detail_fields"] = filled
    record["source_url"] = url


def add_rule_values(record, spec, page_url, context):
    """Values the harness adds (not read from a page): listed in _context_fields so verification skips them."""
    added = list(context)
    if spec.get("contract") == "company":
        if empty(record.get("country")) and spec.get("country"):
            record["country"] = spec["country"]
            added.append("country")
        if empty(record.get("source_url")):
            record["source_url"] = page_url
        added.append("source_url")
    if added:
        record["_context_fields"] = added


async def run_web_source(source_id, spec, max_pages=None, max_urls=None, client=None, start_page=None):
    """start_page (1 = first): continue a crawl after the pages already collected (paging otherwise stops
    at the first page with nothing new)."""
    summary = {
        "source": source_id,
        "pages_fetched": 0,
        "records_extracted": 0,
        "records_saved": 0,
        "detail_pages_fetched": 0,
        "detail_errors": 0,
        "details_skipped_limit": 0,
        "blocked": [],
        "robots_disallowed": [],
        "errors": [],
        "empty_pages": 0,
    }
    if sources.is_agent_source(spec) and spec.get("approved") and health.is_flagged(source_id):
        return dict(summary, refused="needs_repair: fix the rules (save_rules), test them, and a person approves again",
                    health=health.read_flag(source_id))
    pagination = spec.get("pagination") or {}
    if max_pages is None:
        max_pages = pagination.get("max_pages", 1)
    trial = sources.trial_only(spec)
    detail_limit = (spec.get("detail") or {}).get("max_per_page", 1000)
    if trial:
        # agent rules a person has not approved: a few trial pages only
        max_pages = min(max_pages, config.AGENT_MAX_PAGES)
        max_urls = min(max_urls or config.AGENT_MAX_PAGES, config.AGENT_MAX_PAGES)
        detail_limit = min(detail_limit, config.AGENT_TRIAL_DETAILS)
        summary["trial"] = {"max_pages": max_pages, "max_urls": max_urls, "details_per_page": detail_limit,
                            "note": "rules not approved yet: python -m harness.cli approve " + source_id}
    dedupe_key = spec.get("dedupe_key")
    seen = set()
    for old in storage.read_records(source_id):
        if dedupe_key and old.get(dedupe_key):
            seen.add(old.get(dedupe_key))

    targets = expand_urls(spec)
    if max_urls is not None:
        targets = targets[:max_urls]

    saved_records = []
    own_client = client is None
    if own_client:
        client = ScraplingClient()
        await client.__aenter__()
    try:
        for target in targets:
            base_url = target["url"]
            if not robots.allowed(base_url):
                summary["robots_disallowed"].append(base_url)
                continue
            extra_delay = robots.crawl_delay(base_url)

            first = max(int(start_page or 1), 1) - 1 if pagination else 0
            page_number = first
            stop = False
            while page_number < first + max_pages:
                params = page_params(pagination, page_number)
                full_url = base_url
                if params:
                    full_url = base_url + ("&" if "?" in base_url else "?") + urlencode(params)
                    if not robots.allowed(full_url):
                        summary["robots_disallowed"].append(full_url)
                        break
                if extra_delay > 0:
                    time.sleep(extra_delay)

                for attempt in (1, 2):           # one retry: a slow site often answers a moment later
                    page = await client.fetch(base_url, params=params,
                                              wait_selector=spec.get("wait_selector"),
                                              use_browser=spec.get("fetch", "http") == "browser",
                                              timeout=spec.get("timeout"))
                    summary["pages_fetched"] = summary["pages_fetched"] + 1
                    if not page["error"] or page["blocked"]:
                        break
                    summary["list_retries"] = summary.get("list_retries", 0) + 1
                if page["error"]:
                    summary["errors"].append(full_url + " -> " + page["error"][:200])
                    break
                if page["blocked"]:
                    summary["blocked"].append(full_url + " (status " + str(page["status"]) + ")")
                    stop = True
                    break
                if page["status"] != 200 or page["html"] == "":
                    summary["errors"].append(full_url + " -> status " + str(page["status"]))
                    break

                records = extract.extract(page["html"], full_url, spec["extract"])
                summary["records_extracted"] += len(records)
                new_records = []
                for record in records:
                    for name in target["context"]:
                        record[name] = target["context"][name]
                    if dedupe_key:
                        key = record.get(dedupe_key)
                        if key in seen:
                            continue
                        seen.add(key)
                    new_records.append(record)

                if len(new_records) == 0:
                    summary["empty_pages"] = summary["empty_pages"] + 1
                    break

                sha = storage.save_snapshot(source_id, full_url, page["html"])
                if spec.get("detail"):
                    if not await add_details(client, source_id, spec, new_records, full_url, summary, detail_limit):
                        stop = True
                for record in new_records:
                    add_rule_values(record, spec, full_url, target["context"])
                saved = storage.save_records(source_id, new_records, full_url, sha, page["via"])
                summary["records_saved"] = summary["records_saved"] + saved
                saved_records += new_records
                page_number = page_number + 1
                if stop or not pagination:
                    break
            if stop:
                break
    except storage.BudgetExceeded as error:
        summary["errors"].append(str(error))
    finally:
        if own_client:
            await client.__aexit__(None, None, None)
    summary["health"] = health.after_run(source_id, spec, summary, saved_records)
    return summary
