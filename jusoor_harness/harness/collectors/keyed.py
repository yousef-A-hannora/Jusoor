"""
Sources that need a key or a file from a person. Each one checks what it
needs first and returns a summary with "skipped" when it is missing.

  pdl_free_companies   file in data/inbox/ (People Data Labs, CC-BY-4.0)
  dubai_pulse_*        CSV in data/inbox/ or API keys (after approval)
  wathq_cr             WATHQ_API_KEY + data/inbox/cr_numbers.txt
  search_exa           EXA_API_KEY
  search_firecrawl     FIRECRAWL_API_KEY
"""

import csv
import io
import os
import time
import zipfile

from harness import config
from harness import storage
from harness.collectors import http_api

PDL_COUNTRIES = ["egypt", "saudi arabia", "united arab emirates", "kuwait"]

SIGNAL_QUERIES = [
    "opens new branch in Riyadh",
    "Egyptian company expands to Saudi Arabia",
    "new factory Egypt",
    "Egypt startup raises seed round",
    "Saudi startup raises funding",
    "company launches in Dubai",
    "new warehouse Dubai logistics",
    "Kuwait company expansion",
    "تفتتح فرعا جديدا في الرياض",
    "افتتاح مصنع جديد في مصر",
]


def skipped(source, why):
    return {"source": source, "skipped": True, "why": why, "rows": 0}


# ---------------- People Data Labs (file) ----------------

def run_pdl():
    source = "pdl_free_companies"
    path = None
    if os.path.isdir(config.INBOX_DIR):
        for name in os.listdir(config.INBOX_DIR):
            lower = name.lower()
            if "company" in lower and (lower.endswith(".csv") or lower.endswith(".zip")):
                path = os.path.join(config.INBOX_DIR, name)
    if path is None:
        return skipped(source, "put the PDL Free Company Dataset file in data/inbox/")

    archive = None
    if path.lower().endswith(".zip"):
        archive = zipfile.ZipFile(path)
        text_file = None
        for name in archive.namelist():
            if name.lower().endswith(".csv"):
                text_file = io.TextIOWrapper(archive.open(name), encoding="utf-8", errors="replace")
                break
        if text_file is None:
            return skipped(source, "no CSV inside " + path)
    else:
        text_file = open(path, encoding="utf-8", errors="replace", newline="")

    total = 0
    scanned = 0
    batch = []
    for row in csv.DictReader(text_file):
        scanned = scanned + 1
        if (row.get("country") or "").strip().lower() in PDL_COUNTRIES:
            batch.append(dict(row))
        if len(batch) >= 5000:
            total = total + storage.save_records(source, batch, path, "", "file")
            batch = []
    total = total + storage.save_records(source, batch, path, "", "file")
    text_file.close()
    if archive is not None:
        archive.close()
    return {"source": source, "rows": total, "scanned": scanned}


# ---------------- Dubai Pulse (CSV or API) ----------------

DUBAI_TOKEN_URL = "https://api.dubaipulse.gov.ae/oauth/client_credential/accesstoken"
DUBAI_DATASETS = {
    "dubai_pulse_ded_licenses": {"csv": "ded_licenses.csv", "api_url": ""},
    "dubai_pulse_food_businesses": {"csv": "food_businesses.csv", "api_url": ""},
}


def run_dubai_pulse(source):
    settings = DUBAI_DATASETS[source]
    csv_path = os.path.join(config.INBOX_DIR, settings["csv"])
    if os.path.exists(csv_path):
        total = 0
        batch = []
        with open(csv_path, encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                batch.append(dict(row))
                if len(batch) >= 5000:
                    total = total + storage.save_records(source, batch, csv_path, "", "file")
                    batch = []
        total = total + storage.save_records(source, batch, csv_path, "", "file")
        return {"source": source, "rows": total, "via": "csv"}

    if config.DUBAI_PULSE_CLIENT_ID == "" or settings["api_url"] == "":
        return skipped(source, "needs " + settings["csv"] + " in data/inbox/ or Dubai Pulse API keys + api_url")

    def token():
        status, data = http_api.request_json(
            DUBAI_TOKEN_URL, method="POST", params={"grant_type": "client_credentials"},
            form={"client_id": config.DUBAI_PULSE_CLIENT_ID, "client_secret": config.DUBAI_PULSE_CLIENT_SECRET},
        )
        if status != 200:
            return None
        return data.get("access_token")

    access = token()
    token_time = time.time()
    total = 0
    offset = 0
    while access is not None:
        if time.time() - token_time > 25 * 60:
            access = token()
            token_time = time.time()
            if access is None:
                break
        status, data = http_api.request_json(
            settings["api_url"], params={"limit": 1000, "offset": offset},
            headers={"Authorization": "Bearer " + access},
        )
        if status != 200:
            break
        rows = data.get("results", data.get("data", []))
        if len(rows) == 0:
            break
        total = total + storage.save_records(source, rows, settings["api_url"], "", "dubai_pulse_api")
        offset = offset + 1000
        time.sleep(config.DELAY_SECONDS)
    return {"source": source, "rows": total, "via": "api"}


# ---------------- Wathq (Saudi commercial register) ----------------

WATHQ_BASE_URL = "https://api.wathq.sa/v5/commercialregistration"


def valid_cr(value):
    value = str(value).strip()
    return len(value) == 10 and value.isdigit() and value.startswith("7")


def run_wathq(limit=100):
    source = "wathq_cr"
    if config.WATHQ_API_KEY == "":
        return skipped(source, "needs WATHQ_API_KEY")
    path = os.path.join(config.INBOX_DIR, "cr_numbers.txt")
    numbers = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                cr = line.strip()
                if valid_cr(cr) and cr not in numbers:
                    numbers.append(cr)
    if len(numbers) == 0:
        return skipped(source, "needs data/inbox/cr_numbers.txt (10 digits, starts with 7)")

    total = 0
    errors = []
    for cr in numbers[:limit]:
        url = WATHQ_BASE_URL + "/info/" + cr
        status, data = http_api.request_json(url, params={"language": "en"}, headers={"apiKey": config.WATHQ_API_KEY}, retries=1)
        if status == 401:
            errors.append("401: key rejected, stopped")
            break
        if status != 200:
            errors.append(cr + ": " + str(status))
            continue
        data["looked_up_cr"] = cr
        total = total + storage.save_records(source, [data], url, "", "wathq_api")
        time.sleep(config.DELAY_SECONDS)
    return {"source": source, "rows": total, "errors": errors}


# ---------------- Search APIs ----------------

def run_exa(results_per_query=25):
    source = "search_exa"
    if config.EXA_API_KEY == "":
        return skipped(source, "needs EXA_API_KEY")
    total = 0
    for query in SIGNAL_QUERIES:
        status, data = http_api.request_json(
            "https://api.exa.ai/search", method="POST",
            headers={"x-api-key": config.EXA_API_KEY},
            body={"query": query, "numResults": results_per_query, "contents": {"text": {"maxCharacters": 3000}}},
        )
        if status != 200:
            continue
        records = []
        for item in data.get("results", []):
            records.append({
                "url": item.get("url"), "title": item.get("title"),
                "published_date": item.get("publishedDate"), "text": item.get("text"), "query": query,
            })
        total = total + storage.save_records(source, records, "https://api.exa.ai/search", "", "exa_api")
        time.sleep(config.DELAY_SECONDS)
    return {"source": source, "rows": total}


def run_firecrawl(results_per_query=20):
    source = "search_firecrawl"
    if config.FIRECRAWL_API_KEY == "":
        return skipped(source, "needs FIRECRAWL_API_KEY")
    total = 0
    for query in SIGNAL_QUERIES:
        status, data = http_api.request_json(
            "https://api.firecrawl.dev/v2/search", method="POST",
            headers={"Authorization": "Bearer " + config.FIRECRAWL_API_KEY},
            body={"query": query, "limit": results_per_query},
        )
        if status != 200:
            continue
        items = data.get("data", {})
        if isinstance(items, dict):
            items = items.get("web", [])
        records = []
        for item in items:
            records.append({"url": item.get("url"), "title": item.get("title"),
                            "description": item.get("description"), "query": query})
        total = total + storage.save_records(source, records, "https://api.firecrawl.dev/v2/search", "", "firecrawl_api")
        time.sleep(config.DELAY_SECONDS)
    return {"source": source, "rows": total}
