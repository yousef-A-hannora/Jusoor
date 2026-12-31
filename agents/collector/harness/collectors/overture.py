"""
Overture Maps Places (free; CDLA Permissive 2.0 / Apache 2.0, monthly).

Public GeoParquet on S3 (no account). DuckDB reads only what it needs:
  1. a bounding box per country (fast: Parquet row-group statistics)
  2. then the exact country from addresses[1].country (fixes the overlap of
     the boxes: the Saudi box also covers Kuwait, Qatar, Bahrain, UAE...)

The release is found by listing the S3 bucket (the old releases.json URL
now returns HTML). The schema changes between releases ("categories" ->
"taxonomy"), so columns are chosen after reading the schema (DESCRIBE).

Output: data/raw/overture_places/<cc>_<release>.parquet
Stats:  count_all() gives the full row count per country (no download).
"""

import os
import re

import duckdb

from harness import config
from harness import storage
from shared.url_safety import fetch as safe_fetch

SOURCE = "overture_places"
BUCKET_LIST = "https://overturemaps-us-west-2.s3.amazonaws.com/?list-type=2&prefix=release/&delimiter=/"

COUNTRY_BOXES = {
    "EG": (24.6, 21.9, 37.1, 31.8),
    "SA": (34.4, 16.2, 55.8, 32.3),
    "AE": (51.4, 22.5, 56.5, 26.2),
    "KW": (46.5, 28.5, 48.5, 30.2),
}


def latest_release():
    response = safe_fetch(BUCKET_LIST, headers={"User-Agent": config.USER_AGENT}, timeout=30,
                          max_bytes=1_000_000, expected_content_types=("application/xml", "text/xml", "text/plain"))
    xml = response.text
    releases = re.findall(r"<Prefix>release/([0-9][^<]*)/</Prefix>", xml)
    releases.sort()
    return releases[-1]


def connect():
    db = duckdb.connect()
    db.execute("INSTALL httpfs; LOAD httpfs;")
    db.execute("SET s3_region='us-west-2';")
    return db


def source_path(release):
    return "s3://overturemaps-us-west-2/release/" + release + "/theme=places/type=place/*"


def schema(db, release):
    rows = db.execute("DESCRIBE SELECT * FROM read_parquet('" + source_path(release) + "', hive_partitioning=1)").fetchall()
    columns = {}
    for row in rows:
        columns[row[0]] = row[1]
    return columns


def select_list(columns):
    """Readable, flat columns. Only uses columns that exist in this release."""
    parts = ["id", "names.primary AS name"]
    if "basic_category" in columns:
        parts.append("basic_category")
    if "taxonomy" in columns:
        parts.append("taxonomy.primary AS category")
        if "hierarchy" in columns["taxonomy"]:
            parts.append("taxonomy.hierarchy AS category_path")
    if "categories" in columns:
        parts.append("categories.primary AS category_legacy")
        parts.append("categories.alternate AS category_alternates")
    for name in ["confidence", "websites", "socials", "emails", "phones", "operating_status"]:
        if name in columns:
            parts.append(name)
    if "brand" in columns:
        parts.append("brand.names.primary AS brand")
    parts.append("addresses[1].freeform AS address")
    parts.append("addresses[1].locality AS locality")
    parts.append("addresses[1].region AS region")
    parts.append("addresses[1].postcode AS postcode")
    parts.append("addresses[1].country AS country")
    parts.append("sources[1].dataset AS source_dataset")
    parts.append("(bbox.xmin + bbox.xmax) / 2 AS lon")
    parts.append("(bbox.ymin + bbox.ymax) / 2 AS lat")
    return ", ".join(parts)


def where_country(code):
    box = COUNTRY_BOXES[code]
    return (
        "bbox.xmin >= " + str(box[0]) + " AND bbox.xmax <= " + str(box[2]) +
        " AND bbox.ymin >= " + str(box[1]) + " AND bbox.ymax <= " + str(box[3]) +
        " AND addresses[1].country = '" + code + "'"
    )


def count_all(release=None):
    """Full number of places per country (for the statistics)."""
    if release is None:
        release = latest_release()
    db = connect()
    counts = {}
    for code in COUNTRY_BOXES:
        query = "SELECT COUNT(*) FROM read_parquet('" + source_path(release) + "', hive_partitioning=1) WHERE " + where_country(code)
        counts[code] = db.execute(query).fetchone()[0]
    return {"release": release, "counts": counts}


def run(max_rows_per_country=200000, countries=None):
    release = latest_release()
    db = connect()
    columns = schema(db, release)
    folder = os.path.join(config.RAW_DIR, SOURCE)
    os.makedirs(folder, exist_ok=True)
    if countries is None:
        countries = list(COUNTRY_BOXES.keys())

    summary = {"source": SOURCE, "release": release, "files": {}, "rows": 0, "schema_columns": list(columns.keys())}
    for code in countries:
        storage.check_budget(0)
        out_file = os.path.join(folder, code.lower() + "_" + release + ".parquet")
        # Highest-confidence places first, so a capped sample keeps the best rows
        query = (
            "COPY (SELECT " + select_list(columns) +
            " FROM read_parquet('" + source_path(release) + "', hive_partitioning=1)" +
            " WHERE " + where_country(code) +
            " ORDER BY confidence DESC NULLS LAST LIMIT " + str(int(max_rows_per_country)) +
            ") TO '" + out_file + "' (FORMAT PARQUET, COMPRESSION ZSTD)"
        )
        db.execute(query)
        rows = db.execute("SELECT COUNT(*) FROM read_parquet('" + out_file + "')").fetchone()[0]
        size_mb = round(os.path.getsize(out_file) / 1024 / 1024, 2)
        summary["files"][code] = {"rows": rows, "size_mb": size_mb, "path": out_file}
        summary["rows"] = summary["rows"] + rows
        storage.check_budget(0)
    summary["collected_at"] = storage.now_utc()
    return summary
