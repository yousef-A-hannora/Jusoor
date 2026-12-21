"""
Company websites: the evidence layer for the Verifier agent.

Domains come from data we already collected (Overture "websites", OSM
"website" tag) or data/inbox/domains.txt. For each domain, Scrapling MCP
fetches "/", then "/about" and "/contact" only if the home page worked
(a dead domain costs one request, not five).

Saved: title, page text (first 15,000 characters), generic company emails
only (info@, sales@ ...). Personal emails are never saved.
"""

import json
import os
import re
from urllib.parse import urlparse

import duckdb

from harness import config
from harness import extract
from harness import robots
from harness import storage
from harness.scrapling_mcp import ScraplingClient

SOURCE = "company_websites"
EXTRA_PAGES = ["/about", "/about-us", "/contact", "/contact-us"]
GENERIC_EMAIL_STARTS = [
    "info", "sales", "contact", "hello", "support", "office", "admin",
    "enquiries", "inquiries", "marketing", "business", "careers", "hr",
]
EMAIL_PATTERN = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# Not a company's own website (same idea as NOT_COMPANY_HOSTS in warehouse/build.py)
SKIP_HOSTS = ["facebook.com", "fb.com", "fb.me", "instagram.com", "twitter.com", "x.com", "linkedin.com",
              "wa.me", "whatsapp.com", "youtube.com", "youtu.be", "tiktok.com", "google.com", "goo.gl",
              "g.page", "business.site", "linktr.ee", "t.me", "snapchat.com", "bit.ly", "linkin.bio",
              "talabat.com", "deliveroo.ae", "hungerstation.com", "jahez.net", "noon.com",
              "tripadvisor.com", "booking.com", "apple.com"]


def clean_domain(value):
    if value is None:
        return ""
    value = str(value).strip().lower()
    if value == "":
        return ""
    if not value.startswith("http"):
        value = "http://" + value
    host = urlparse(value).netloc.split(":")[0]
    if host.startswith("www."):
        host = host[4:]
    for skip in SKIP_HOSTS:
        if host == skip or host.endswith("." + skip):
            return ""
    if "." not in host:
        return ""
    return host


def collect_domains(max_domains):
    domains = []

    def add(value):
        domain = clean_domain(value)
        if domain != "" and domain not in domains:
            domains.append(domain)

    inbox = os.path.join(config.INBOX_DIR, "domains.txt")
    if os.path.exists(inbox):
        with open(inbox, encoding="utf-8") as f:
            for line in f:
                add(line)

    folder = os.path.join(config.RAW_DIR, "overture_places")
    if os.path.isdir(folder) and len(domains) < max_domains:
        query = (
            "SELECT websites[1] FROM read_parquet('" + folder.replace("\\", "/") + "/*.parquet') "
            "WHERE websites IS NOT NULL AND len(websites) > 0 ORDER BY confidence DESC LIMIT " + str(max_domains * 3)
        )
        for row in duckdb.connect().execute(query).fetchall():
            add(row[0])
            if len(domains) >= max_domains:
                break

    if len(domains) < max_domains:
        for record in storage.read_records("osm_businesses"):
            add(record.get("website"))
            if len(domains) >= max_domains:
                break
    return domains[:max_domains]


def generic_emails(text):
    found = []
    for email in EMAIL_PATTERN.findall(text):
        email = email.lower()
        start = email.split("@")[0]
        if email.endswith((".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp")):
            continue
        for generic in GENERIC_EMAIL_STARTS:
            if start == generic or start.startswith(generic + ".") or start.startswith(generic + "-") or start == generic + "s":
                if email not in found:
                    found.append(email)
    return found


async def run_async(max_domains=200):
    summary = {"source": SOURCE, "domains": 0, "pages_saved": 0, "dead_or_blocked": 0, "robots_disallowed": 0}
    client = ScraplingClient()
    async with client:
        await collect_pages(client, max_domains, summary)
    summary["requests"] = client.calls
    if summary["domains"] > 0:
        summary["requests_per_domain"] = round(client.calls / summary["domains"], 2)
    summary["collected_at"] = storage.now_utc()
    os.makedirs(config.REPORT_DIR, exist_ok=True)
    with open(os.path.join(config.REPORT_DIR, "websites_run.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2)
    return summary


async def collect_pages(client, max_domains, summary):
    domains = collect_domains(max_domains)
    summary["domains"] = len(domains)
    for domain in domains:
        home_ok = False
        for path in [""] + EXTRA_PAGES:
            if path != "" and not home_ok:
                break
            url = "https://" + domain + (path if path != "" else "/")
            if not robots.allowed(url):
                summary["robots_disallowed"] = summary["robots_disallowed"] + 1
                break
            page = await client.fetch(url)
            if page["error"] or page["blocked"] or page["status"] != 200 or page["html"] == "":
                if path == "":
                    summary["dead_or_blocked"] = summary["dead_or_blocked"] + 1
                continue
            if path == "":
                home_ok = True
            text = extract.page_text(page["html"])
            title_info = extract.outline(page["html"], url, max_items=1)
            record = {
                "domain": domain,
                "page": path if path != "" else "/",
                "final_url": page["url"],
                "title": title_info["title"],
                "text": text[:15000],
                "company_emails": generic_emails(page["html"]),
            }
            try:
                sha = storage.save_snapshot(SOURCE, url, page["html"])
                storage.save_records(SOURCE, [record], url, sha, page["via"])
            except storage.BudgetExceeded as error:
                summary["stopped"] = str(error)
                return summary
            summary["pages_saved"] = summary["pages_saved"] + 1
    return summary
