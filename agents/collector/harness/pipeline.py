"""
The insert pipeline for crawler data: the only way new crawler rows reach the warehouse.

  python -m harness.pipeline stage [--source yello_ae ...]   check new crawler rows into data/staged/
  python -m harness.pipeline run   [--source ...]            stage, then rebuild the warehouse
  python -m harness.pipeline status                          what is waiting, staged and rejected

Sources marked `gate: true` in sources.yaml are read by warehouse/build.py from data/staged/
only, never from data/raw/. A crawler keeps appending to data/raw/<source>/<day>.jsonl;
`stage` reads only the complete lines added since its last run (a byte watermark per file),
so it is safe while the crawler is running, and never changes the raw files.

Every new row must pass, in order:
  1. verification   every value is found again in the page it came from (its _snapshot),
                    or, without a snapshot, the source's required_fields are present
  2. contract       a real company name (2-300 characters, letters, not a placeholder),
                    a country in scope, a map position inside the country if given
Rows that fail go to data/reports/rejected_stage_<source>.jsonl with the reasons.
Agent-built sources (contract: company in sources.agent.yaml) are forced into the company contract
here (harness/ingest.py clean_row: phone to E.164, website to domain, freemail out ...), keeping
source_url and their proof pages; the warehouse then reads them like a team submission.
Cleaning that is not a rejection (phone to E.164, social sites out of website, freemail out)
is done once, in the warehouse build, the same for every source.
Then the build merges duplicates, enforces schema/warehouse_companies.sql and stores every company in
exactly one data level: gold.companies, silver.companies or bronze.companies (same columns; the level
comes from contact, category and description). A company whose data improves moves up a level.
"""

import argparse
import glob
import json
import os
import re
import subprocess
import sys

from harness import config
from harness import ingest
from harness import sources
from harness import storage
from harness import verify

# rough boxes, same idea as the warehouse build (a point outside its country is a wrong geocode)
COUNTRY_BOX = {"EG": (21.5, 32.0, 24.5, 37.5), "SA": (15.5, 33.0, 34.0, 56.0), "AE": (22.5, 26.5, 51.0, 56.5),
               "KW": (28.4, 30.2, 46.4, 48.6), "BH": (25.5, 26.4, 50.3, 50.8), "QA": (24.4, 26.3, 50.6, 51.8),
               "OM": (16.5, 26.5, 51.8, 60.0), "JO": (29.0, 33.5, 34.8, 39.4)}


def gated_sources():
    """gate: true in sources.yaml, plus every APPROVED agent-built source with contract: company. Trial rows of
    unapproved agent rules are checked (verify_source -> stage_source dry run) but never staged."""
    all_sources = sources.load_sources()
    return {sid: spec for sid, spec in all_sources.items()
            if isinstance(spec, dict) and spec.get("gate") and not sources.trial_only(spec)}


def watermark_path(source_id):
    return os.path.join(config.STAGED_DIR, source_id, "_watermark.json")


def read_watermark(source_id):
    try:
        with open(watermark_path(source_id), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def new_lines(path, offset):
    """Complete lines after offset; returns (lines, new_offset). A half-written last line waits for next time."""
    with open(path, "rb") as f:
        f.seek(offset)
        data = f.read()
    end = data.rfind(b"\n")
    if end < 0:
        return [], offset
    chunk = data[:end + 1]
    return chunk.decode("utf-8").splitlines(), offset + len(chunk)


def contract_reasons(record, spec):
    reasons = []
    name = ingest.text(record.get(spec.get("name_field", "company_name")))
    if not name or len(name) < 2 or len(name) > 300 or name.lower() in ingest.PLACEHOLDER_NAMES \
            or not re.search(r"[A-Za-z؀-ۿ]", name):
        reasons.append("company_name missing or not a name")
    country, _ = ingest.clean_country(record.get("country") or spec.get("country"))
    if not country:
        reasons.append("country missing or not in scope")
    lat, lon = record.get("lat"), record.get("lon")
    if lat not in (None, "") and lon not in (None, "") and country in COUNTRY_BOX:
        try:
            la, lo = float(lat), float(lon)
            s, n, w, e = COUNTRY_BOX[country]
            if not (s <= la <= n and w <= lo <= e):
                reasons.append("map position outside " + country)
        except (TypeError, ValueError):
            reasons.append("lat/lon not numbers")
    return reasons


def stage_source(source_id, spec, dry_run=False):
    """dry_run: check every raw row (from the start, ignoring the watermark) and report, but write nothing."""
    raw_dir = os.path.join(config.RAW_DIR, source_id)
    out_dir = os.path.join(config.STAGED_DIR, source_id)
    if not dry_run:
        os.makedirs(out_dir, exist_ok=True)
    marks = {} if dry_run else read_watermark(source_id)
    context_fields = spec.get("context_fields", [])
    required = spec.get("required_fields", [])
    now = storage.now_utc()
    counts = {"read": 0, "staged": 0, "rejected": 0, "bad_json": 0}
    reasons = {}
    indexes = {}
    rejected_path = os.path.join(config.REPORT_DIR, "rejected_stage_" + source_id + ".jsonl")
    os.makedirs(config.REPORT_DIR, exist_ok=True)
    for path in sorted(glob.glob(os.path.join(raw_dir, "*.jsonl"))):
        name = os.path.basename(path)
        lines, new_offset = new_lines(path, marks.get(name, 0))
        if not lines:
            continue
        good, bad = [], []
        for line in lines:
            if not line.strip():
                continue
            counts["read"] += 1
            try:
                record = json.loads(line)
            except ValueError:
                counts["bad_json"] += 1
                bad.append({"_line": line[:500], "_stage_reasons": ["not valid JSON"]})
                continue
            if len(indexes) > 500:                  # keep memory small on long runs
                indexes.clear()
            if record.get("_snapshot"):
                failed = ["not found in its page: " + f
                          for f in verify.record_failures(source_id, record, context_fields, required, indexes)]
            else:
                failed = ["missing required field: " + f for f in verify.check_structured(record, required)]
            failed += contract_reasons(record, spec)
            cleaned = None
            if not failed and spec.get("contract") == "company":
                # agent-built source: values are forced into the company contract here (same cleaning as
                # team files), so the warehouse reads them like any contract-shaped source
                cleaned, contract_fail, _warnings = ingest.clean_row(record, now)
                failed += contract_fail
                if cleaned is not None:
                    for key in ("_source", "_url", "_snapshot", "_detail_url", "_detail_snapshot", "_fetched_via",
                                "_collected_at"):
                        if record.get(key) not in (None, ""):
                            cleaned[key] = record[key]
                    if not record.get("collected_at") and record.get("_collected_at"):
                        cleaned["collected_at"], _ = ingest.clean_datetime(record["_collected_at"], now)
                    if _warnings:
                        cleaned["_warnings"] = _warnings
                    record = cleaned
            if failed:
                record["_stage_reasons"] = failed
                bad.append(record)
                for r in failed:
                    reasons[r] = reasons.get(r, 0) + 1
            else:
                record["_verified"] = True
                record["_staged_at"] = now
                good.append(record)
        counts["staged"] += len(good)
        counts["rejected"] += len(bad)
        if dry_run:
            reports_first = counts.setdefault("first_rejected", [])
            for r in bad[:3 - len(reports_first)]:
                reports_first.append({k: r.get(k) for k in ("company_name", "_stage_reasons", "_url", "_detail_url")})
            continue
        # rows first, watermark last: a crash in between only re-stages rows, which the build de-duplicates
        if good:
            with open(os.path.join(out_dir, name), "a", encoding="utf-8") as f:
                for r in good:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
        if bad:
            with open(rejected_path, "a", encoding="utf-8") as f:
                for r in bad:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
        marks[name] = new_offset
        tmp = watermark_path(source_id) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(marks, f, indent=1)
        os.replace(tmp, watermark_path(source_id))
    report = {"source": source_id, "staged_at": now, **counts, "reject_reasons": reasons}
    if dry_run:
        report["passed"] = report.pop("staged")
        report["dry_run"] = "checked only: trial rows reach the warehouse after a person approves the rules"
        return report
    from harness import health
    flagged = health.after_stage(source_id, spec, counts)
    if flagged:
        report["needs_repair"] = flagged["problems"]
    totals_path = os.path.join(config.REPORT_DIR, "stage_" + source_id + ".json")
    try:
        with open(totals_path, encoding="utf-8") as f:
            totals = json.load(f).get("totals", {})
    except (OSError, ValueError):
        totals = {}
    for k in ("read", "staged", "rejected"):
        totals[k] = totals.get(k, 0) + counts[k]
    report["totals"] = totals
    with open(totals_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    return report


def count_lines(paths):
    n = 0
    for p in paths:
        with open(p, "rb") as f:
            n += sum(1 for _ in f)
    return n


def status():
    out = []
    for source_id in gated_sources():
        raw = sorted(glob.glob(os.path.join(config.RAW_DIR, source_id, "*.jsonl")))
        marks = read_watermark(source_id)
        waiting_bytes = sum(max(0, os.path.getsize(p) - marks.get(os.path.basename(p), 0)) for p in raw)
        staged = glob.glob(os.path.join(config.STAGED_DIR, source_id, "*.jsonl"))
        rejected = os.path.join(config.REPORT_DIR, "rejected_stage_" + source_id + ".jsonl")
        out.append({"source": source_id, "raw_rows": count_lines(raw), "staged_rows": count_lines(staged),
                    "rejected_rows": count_lines([rejected]) if os.path.exists(rejected) else 0,
                    "waiting_bytes": waiting_bytes})
    return out


def build_warehouse():
    import duckdb
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, PYTHONPATH=root)
    registry = os.path.join(os.path.dirname(config.WAREHOUSE_PATH), "company_ids.duckdb").replace("\\", "/")

    def max_id():
        if not os.path.exists(registry):
            return 0
        con = duckdb.connect(registry, read_only=True)
        try:
            return con.execute("SELECT coalesce(max(company_id), 0) FROM company_ids").fetchone()[0]
        except duckdb.Error:
            return 0
        finally:
            con.close()

    before = max_id()
    result = subprocess.run([sys.executable, os.path.join(root, "warehouse", "build.py")], env=env,
                            capture_output=True, text=True, encoding="utf-8")
    if result.returncode != 0:
        return {"ok": False, "error": (result.stderr or result.stdout)[-2000:]}
    db = duckdb.connect(config.WAREHOUSE_PATH, read_only=True)
    q = lambda s: db.execute(s).fetchone()[0]
    out = {"ok": True,
           "companies": q("SELECT count(*) FROM analytics.companies"),
           "levels": {level: q("SELECT count(*) FROM " + level + ".companies") for level in ("gold", "silver", "bronze")},
           # ids are never reused, so the ids above the old maximum are the companies new in this run
           "new_companies": q("SELECT count(*) FROM analytics.companies WHERE company_id > " + str(int(before))),
           "moved_up": q("SELECT count(*) FROM analytics.level_changes WHERE direction = 'up'"),
           "moved_down": q("SELECT count(*) FROM analytics.level_changes WHERE direction = 'down'"),
           "rejected_by_schema": q("SELECT count(*) FROM meta.rejected_companies")}
    db.close()
    return out


def main(argv=None):
    p = argparse.ArgumentParser(description="Crawler insert pipeline: stage -> warehouse")
    p.add_argument("command", choices=["stage", "run", "status"])
    p.add_argument("--source", action="append", help="gated source id (default: all gated sources)")
    a = p.parse_args(argv)
    gated = gated_sources()
    if a.command == "status":
        print(json.dumps(status(), indent=1))
        return 0
    chosen = a.source or list(gated)
    unknown = [s for s in chosen if s not in gated]
    if unknown:
        print(json.dumps({"error": "not a gated source (add gate: true in sources.yaml): " + ", ".join(unknown)}))
        return 2
    reports = [stage_source(s, gated[s]) for s in chosen]
    out = {"stage": reports}
    if a.command == "run":
        out["warehouse"] = build_warehouse()
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0 if out.get("warehouse", {"ok": True})["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
