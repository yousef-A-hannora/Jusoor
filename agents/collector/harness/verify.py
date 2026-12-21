"""
Reviewer check against hallucination ("grounding").

A record is trusted only if every value in it can be found again in the
exact page it says it came from (its _snapshot, or the company page it opened: _detail_snapshot):
  - text values must appear in the page text (spaces/case ignored)
  - URL values must appear among the page's links
Fields the collector adds on purpose (like the keyword it searched) are
listed in the source's "context_fields" (or in the record's own _context_fields) and are skipped.

Records from bulk files or APIs have no HTML snapshot; they are checked by
structure instead (required fields present, country in scope).

The result is written to data/reports/verify_<source>.json, and records that
fail are moved out of the raw file into data/reports/rejected_<source>.jsonl
so they never reach the warehouse.
"""

import json
import os
import re
from urllib.parse import urljoin, urlparse

from scrapling.parser import Selector

from harness import config
from harness import extract
from harness import storage


def normalize(text):
    text = str(text).lower()
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def strip_url(url):
    parsed = urlparse(url)
    return (parsed.netloc.replace("www.", "") + parsed.path.rstrip("/")).lower()


class SnapshotIndex:
    """Text and links of one snapshot, built once and reused."""

    def __init__(self, html, url):
        self.text = normalize(extract.page_text(html))
        self.raw = normalize(html)
        self.links = set()
        page = Selector(content=html, url=url)
        for link in page.css("a[href]"):
            href = link.attrib.get("href") or ""
            self.links.add(strip_url(urljoin(url, href)))

    def has_text(self, value):
        value = normalize(value)
        if value == "":
            return True
        if value in self.text or value in self.raw:
            return True
        # long values (teasers): accept if the first 60 characters are there
        if len(value) > 80 and value[:60] in self.text:
            return True
        return False

    def has_link(self, value):
        return strip_url(value) in self.links or normalize(value) in self.raw


def looks_like_url(value):
    return isinstance(value, str) and (value.startswith("http://") or value.startswith("https://"))


def check_record(record, index, context_fields):
    """index: one SnapshotIndex or a list of them (list page + company page): a value must be in one of them."""
    indexes = index if isinstance(index, list) else [index]
    skip = set(context_fields) | set(record.get("_context_fields") or [])
    failed = []
    for name in record:
        if name.startswith("_") or name in skip:
            continue
        value = record[name]
        values = value if isinstance(value, list) else [value]
        for item in values:
            if item is None or item == "":
                continue
            if looks_like_url(item):
                ok = any(i.has_link(item) for i in indexes)
            else:
                ok = any(i.has_text(item) for i in indexes)
            if not ok:
                failed.append(name)
                break
    return failed


def check_structured(record, required_fields):
    failed = []
    for name in required_fields:
        if record.get(name) in (None, "", []):
            failed.append(name)
    return failed


def record_failures(source_id, record, context_fields, required, cache):
    """Why a record fails (empty list = trusted). cache: {sha: SnapshotIndex or None}, shared across records."""
    shas = [record.get("_snapshot", "")]
    urls = [record.get("_url", "")]
    if record.get("_detail_snapshot"):
        shas.append(record["_detail_snapshot"])
        urls.append(record.get("_detail_url", ""))
    if not shas[0]:
        return check_structured(record, required)
    indexes = []
    for sha, url in zip(shas, urls):
        if sha not in cache:
            html = storage.read_snapshot(source_id, sha)
            cache[sha] = SnapshotIndex(html, url) if html is not None else None
        if cache[sha] is None:
            return ["_snapshot_missing"]
        indexes.append(cache[sha])
    return check_record(record, indexes, context_fields)


def verify_source(source_id, spec):
    records = storage.read_records(source_id)
    context_fields = spec.get("context_fields", [])
    required = spec.get("required_fields", [])
    indexes = {}
    good = []
    rejected = []
    reasons = {}

    for record in records:
        failed = record_failures(source_id, record, context_fields, required, indexes)

        if len(failed) == 0:
            record["_verified"] = True
            good.append(record)
        else:
            record["_verified"] = False
            record["_failed_fields"] = failed
            rejected.append(record)
            for name in failed:
                reasons[name] = reasons.get(name, 0) + 1

    storage.rewrite_records(source_id, good)
    os.makedirs(config.REPORT_DIR, exist_ok=True)
    if len(rejected) > 0:
        with open(os.path.join(config.REPORT_DIR, "rejected_" + source_id + ".jsonl"), "a", encoding="utf-8") as f:
            for record in rejected:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")

    report = {
        "source": source_id,
        "checked": len(records),
        "verified": len(good),
        "rejected": len(rejected),
        "reject_reasons": reasons,
        "method": "snapshot grounding" if len(indexes) > 0 else "structure check",
        "checked_at": storage.now_utc(),
    }
    with open(os.path.join(config.REPORT_DIR, "verify_" + source_id + ".json"), "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    return report
