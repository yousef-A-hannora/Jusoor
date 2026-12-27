"""data/staged/yello_<cc> (checked by harness/pipeline.py stage) and data/raw/osm_businesses -> core.companies in
PostgreSQL.

    python -m harness.collector.directory_import [--dry-run] [--limit N] [yello_ae yello_eg yello_kw osm_businesses]

Same field rules as warehouse/build.py (build_clean, Yello part). A record whose name is already in the same country
within the same ~300 m grid cell joins that company instead of making a second one (build.py key_merge): the pipeline
gets its _company_id, so a website another company already has is kept as a conflict, never stored twice.
Records already linked (analytics.company_sources) or refused before are skipped, so it is safe to repeat and to
run while the collector works: one short transaction per record.
"""

import argparse
import contextlib
import glob
import json
import os
import re

from harness import config
from harness.collector import db, pipeline
from warehouse.build import YELLO_COUNTRIES

SOURCES = ["yello_ae", "yello_eg", "yello_kw", "osm_businesses"]
FOLDER = {"osm_businesses": config.RAW_DIR}        # not a gated source: OpenStreetMap answers with data, not pages
LOCK = 72031          # advisory lock: one import at a time


def number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def osm_contract(record):
    """An OpenStreetMap element -> contract field names (build.py build_clean, OSM part)."""
    if not record.get("name"):
        return None
    osm_id = str(record["osm_type"]) + "/" + str(record["osm_id"])
    return {"company_name": record["name"], "country": record["country"], "city": record.get("city"),
            "lat": record.get("lat"), "lon": record.get("lon"), "industry": record.get("kind") or None,
            "phone": record.get("phone"), "website": record.get("website"), "email": record.get("email"),
            "source_record_id": osm_id, "source_url": "https://www.openstreetmap.org/" + osm_id,
            "collected_at": record.get("_collected_at")}


def record_id(record):
    return str(record["company_id"]) if "company_id" in record else str(record["osm_type"]) + "/" + str(record["osm_id"])


def to_contract(record):
    """A Yello card -> contract field names, or None for a listing whose map point is outside its country."""
    country = record["country"]
    _, box, code, local = next(c for c in YELLO_COUNTRIES if c[0] == country)
    lat, lon = number(record.get("lat")), number(record.get("lon"))
    real = lat is not None and lon is not None and -90 <= lat <= 90 and -180 <= lon <= 180
    inside = real and box[0] <= lat <= box[1] and box[2] <= lon <= box[3]
    if real and not inside:
        return None
    phone = record.get("phone") or ""
    digits = re.sub(r"[^0-9]", "", phone)
    phone_ok = re.fullmatch("(00)?" + code + "[0-9]{7,10}", digits) or re.fullmatch(local, digits)
    return {"company_name": record.get("company_name"), "country": country,
            "city": (record.get("city_slug") or "").replace("_", " ") or None, "address": record.get("address") or None,
            "lat": lat if inside else None, "lon": lon if inside else None, "phone": phone if phone_ok else None,
            "description": record.get("tagline") or None, "source_record_id": str(record["company_id"]),
            "source_url": record.get("link"), "collected_at": record.get("_collected_at")}


def place_key(name, lat, lon):
    letters = re.sub(r"[\W_]", "", str(name or "").lower())
    if len(letters) < 4 or lat is None or lon is None:
        return None
    return letters, round(lat / 0.003), round(lon / 0.003)


def staged(source):
    for path in sorted(glob.glob(os.path.join(FOLDER.get(source, os.path.join(config.DATA_DIR, "staged")), source, "*.jsonl"))):
        with open(path, encoding="utf-8") as f:
            for line in f:
                if line.endswith("\n"):          # a line still being written has no line end yet
                    yield json.loads(line)


def import_source(conn, source, limit=None):
    known = {r["id"] for r in conn.execute(
        "SELECT source_record_id AS id FROM analytics.company_sources WHERE source = %s UNION "
        "SELECT record->>'source_record_id' FROM staging.records WHERE source = %s", (source, source))}
    counts, todo = {"already_there": 0}, []
    for record in staged(source):
        if record_id(record) in known:
            counts["already_there"] += 1
            continue
        known.add(record_id(record))
        raw = osm_contract(record) if source == "osm_businesses" else to_contract(record)
        if raw is None:
            counts["not_used"] = counts.get("not_used", 0) + 1
        elif limit is None or len(todo) < limit:
            todo.append(raw)
    if not todo:
        return counts

    wanted = {k[0] for k in (place_key(r["company_name"], r["lat"], r["lon"]) for r in todo) if k}
    places = {}
    for row in conn.execute("SELECT company_key, company_id, company_name, lat, lon FROM core.companies "
                            "WHERE country = ANY(%s) AND lat IS NOT NULL AND lon IS NOT NULL", (sorted({r["country"] for r in todo}),)):
        key = place_key(row["company_name"], row["lat"], row["lon"])
        if key and key[0] in wanted:             # the smallest key wins: a website key (d:) beats a name key (n:)
            found = (row["company_key"], row["company_id"])
            places[key] = min(places.get(key, found), found)

    for raw in todo:
        place = place_key(raw["company_name"], raw["lat"], raw["lon"])
        try:
            with conn.transaction():
                staged_id = conn.execute(
                    "INSERT INTO staging.records (source, record, processed_at) VALUES (%s, %s, now()) RETURNING record_id",
                    (source, json.dumps(raw, ensure_ascii=False))).fetchone()["record_id"]
                row = {"record_id": staged_id, "source": source, "record": raw}
                result = "company_gone"
                if place in places:
                    result = pipeline.process_one(conn, {**row, "record": {**raw, "_company_id": places[place][1]}})
                if result == "company_gone":     # no company at this place, or it was rebuilt since: use its own key
                    places.pop(place, None)
                    result = pipeline.process_one(conn, row)
                conn.execute("UPDATE staging.records SET result = %s WHERE record_id = %s", (result, staged_id))
                if place and place not in places and result != "rejected":
                    new = conn.execute(
                        """SELECT c.company_key, c.company_id FROM analytics.company_sources s
                           JOIN core.companies c USING (company_key) WHERE s.source = %s AND s.source_record_id = %s""",
                        (source, raw["source_record_id"])).fetchone()
                    places[place] = (new["company_key"], new["company_id"])
        except Exception as error:               # one bad record must not stop the import; it is tried again next time
            result = "error"
            counts.setdefault("first_error", type(error).__name__ + ": " + str(error)[:200])
        counts[result] = counts.get(result, 0) + 1
    return counts


class DryRun(Exception):
    pass


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("sources", nargs="*", default=SOURCES)
    parser.add_argument("--dry-run", action="store_true", help="do everything, then roll it back")
    parser.add_argument("--limit", type=int)
    args = parser.parse_args(argv)
    conn = db.connect()
    if not conn.execute("SELECT pg_try_advisory_lock(%s) AS ok", (LOCK,)).fetchone()["ok"]:
        print("another import is running")
        return
    for source in args.sources or SOURCES:
        if source not in SOURCES:
            raise SystemExit("unknown source " + source)
        try:
            with conn.transaction() if args.dry_run else contextlib.nullcontext():
                counts = import_source(conn, source, args.limit)
                print(source, json.dumps(counts, ensure_ascii=False), "(dry run, rolled back)" if args.dry_run else "",
                      flush=True)
                if args.dry_run:
                    raise DryRun
        except DryRun:
            pass


if __name__ == "__main__":
    main()
