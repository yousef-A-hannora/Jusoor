"""
Foursquare OS Places (Apache 2.0), gated on Hugging Face since 2026.

Needs HF_TOKEN: a Hugging Face access token of an account that accepted the
dataset terms at https://huggingface.co/datasets/foursquare/fsq-os-places
DuckDB reads the Parquet files straight from Hugging Face (hf:// paths) and
keeps only our 4 countries.

Output: data/raw/foursquare_os_places/<cc>_<release>.parquet
"""

import os

import duckdb

from harness import config
from harness import storage
from harness.collectors import http_api

SOURCE = "foursquare_os_places"
TREE_URL = "https://huggingface.co/api/datasets/foursquare/fsq-os-places/tree/main/release"
COLUMNS = ("fsq_place_id, name, latitude, longitude, address, locality, region, postcode, country, "
           "tel, website, email, facebook_id, instagram, twitter, fsq_category_labels, "
           "date_created, date_refreshed, date_closed, unresolved_flags, fsq_category_ids")


def latest_release():
    status, data = http_api.request_json(TREE_URL, headers={"Authorization": "Bearer " + config.HF_TOKEN})
    if status != 200:
        return None, "HF tree listing failed: " + str(status)
    releases = []
    for item in data:
        name = item.get("path", "")
        if "dt=" in name:
            releases.append(name)
    releases.sort()
    if not releases:
        return None, "no release folders found"
    return releases[-1], ""


def run(countries=None):
    if config.HF_TOKEN == "":
        return {"source": SOURCE, "skipped": True, "why": "needs HF_TOKEN (accept dataset terms first)", "rows": 0}
    if countries is None:
        countries = config.COUNTRIES
    release, error = latest_release()
    if release is None:
        return {"source": SOURCE, "rows": 0, "errors": [error]}

    db = duckdb.connect()
    db.execute("INSTALL httpfs; LOAD httpfs;")
    db.execute("CREATE SECRET hf (TYPE huggingface, TOKEN '" + config.HF_TOKEN.replace("'", "") + "')")
    path = "hf://datasets/foursquare/fsq-os-places/" + release + "/places/parquet/*.parquet"
    folder = os.path.join(config.RAW_DIR, SOURCE)
    os.makedirs(folder, exist_ok=True)
    tag = release.split("dt=")[-1]
    summary = {"source": SOURCE, "release": release, "files": {}, "rows": 0}
    storage.check_budget(0)
    # one pass over the 100 remote files for all countries, then one file per country
    wanted = "', '".join(countries)
    all_file = os.path.join(folder, "_all_" + tag + ".parquet")
    db.execute("COPY (SELECT " + COLUMNS + " FROM read_parquet('" + path + "') WHERE country IN ('" + wanted +
               "')) TO '" + all_file + "' (FORMAT PARQUET, COMPRESSION ZSTD)")
    for code in countries:
        out_file = os.path.join(folder, code.lower() + "_" + tag + ".parquet")
        db.execute("COPY (SELECT * FROM read_parquet('" + all_file + "') WHERE country = '" + code +
                   "') TO '" + out_file + "' (FORMAT PARQUET, COMPRESSION ZSTD)")
        rows = db.execute("SELECT count(*) FROM read_parquet('" + out_file + "')").fetchone()[0]
        summary["files"][code] = {"rows": rows, "size_mb": round(os.path.getsize(out_file) / 1024 / 1024, 2)}
        summary["rows"] = summary["rows"] + rows
    os.remove(all_file)
    summary["collected_at"] = storage.now_utc()
    return summary
