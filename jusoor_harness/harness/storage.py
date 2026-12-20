"""
Storage for the raw files (read by the "raw" views of the warehouse).

Two kinds of files:
  data/snapshots/<source>/<sha>.html.gz   the exact page we read (proof)
  data/raw/<source>/<YYYY-MM-DD>.jsonl    one JSON record per line

Every record gets the same provenance fields:
  _source        collector / source id
  _url           page or API the record came from
  _snapshot      sha of the saved page (lets the reviewer re-check the record)
  _fetched_via   which tool fetched it (e.g. scrapling_mcp:browser_fetch_once)
  _collected_at  UTC time

A hard size budget (JUSOOR_BUDGET_MB, default 5000 MB) covers everything in
data/. When the budget is used up, writes are refused.
"""

import gzip
import hashlib
import json
import os
from datetime import datetime, timezone

from harness import config


class BudgetExceeded(Exception):
    pass


def now_utc():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def folder_size_bytes(folder):
    total = 0
    if not os.path.isdir(folder):
        return 0
    for root, dirs, files in os.walk(folder):
        for name in files:
            total = total + os.path.getsize(os.path.join(root, name))
    return total


def budget_status():
    used = folder_size_bytes(config.RAW_DIR) + folder_size_bytes(config.SNAPSHOT_DIR)
    limit = int(config.BUDGET_MB * 1024 * 1024)
    return {
        "used_mb": round(used / 1024 / 1024, 2),
        "limit_mb": config.BUDGET_MB,
        "left_mb": round((limit - used) / 1024 / 1024, 2),
        "used_bytes": used,
        "limit_bytes": limit,
    }


def check_budget(extra_bytes):
    status = budget_status()
    if status["used_bytes"] + extra_bytes > status["limit_bytes"]:
        raise BudgetExceeded(
            "data budget reached: " + str(status["used_mb"]) + " MB used of " + str(status["limit_mb"]) + " MB"
        )


def save_snapshot(source, url, html):
    """Save the page as gzip. Returns its sha (used as the record's _snapshot)."""
    data = html.encode("utf-8")
    sha = hashlib.sha256(url.encode("utf-8") + b"\n" + data).hexdigest()[:20]
    folder = os.path.join(config.SNAPSHOT_DIR, source)
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, sha + ".html.gz")
    if os.path.exists(path):
        return sha
    packed = gzip.compress(data, compresslevel=6)
    check_budget(len(packed))
    with open(path, "wb") as f:
        f.write(packed)
    return sha


def read_snapshot(source, sha):
    path = os.path.join(config.SNAPSHOT_DIR, source, sha + ".html.gz")
    if not os.path.exists(path):
        return None
    with open(path, "rb") as f:
        return gzip.decompress(f.read()).decode("utf-8", errors="replace")


def records_path(source):
    folder = os.path.join(config.RAW_DIR, source)
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, today() + ".jsonl")


def save_records(source, records, url, snapshot="", fetched_via=""):
    """Append records to today's JSONL file. Returns how many were saved."""
    if len(records) == 0:
        return 0
    collected_at = now_utc()
    lines = []
    for record in records:
        record["_source"] = source
        record["_url"] = url
        record["_snapshot"] = snapshot
        record["_fetched_via"] = fetched_via
        record["_collected_at"] = collected_at
        lines.append(json.dumps(record, ensure_ascii=False))
    text = "\n".join(lines) + "\n"
    check_budget(len(text.encode("utf-8")))
    with open(records_path(source), "a", encoding="utf-8") as f:
        f.write(text)
    return len(records)


def read_records(source):
    """Read back every record saved for a source (all days)."""
    folder = os.path.join(config.RAW_DIR, source)
    records = []
    if not os.path.isdir(folder):
        return records
    for name in sorted(os.listdir(folder)):
        if not name.endswith(".jsonl"):
            continue
        with open(os.path.join(folder, name), encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line != "":
                    records.append(json.loads(line))
    return records


def rewrite_records(source, records):
    """Replace all JSONL files of a source with one file (used after review)."""
    folder = os.path.join(config.RAW_DIR, source)
    if os.path.isdir(folder):
        for name in os.listdir(folder):
            if name.endswith(".jsonl"):
                os.remove(os.path.join(folder, name))
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, today() + ".jsonl"), "w", encoding="utf-8") as f:
        for record in records:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
