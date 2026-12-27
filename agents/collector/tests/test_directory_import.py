"""Yello / OSM import rules and the loop's stop rule. No internet. Run: python -m tests.test_directory_import
The database part runs when JUSOOR_TEST_PG_DSN points to an empty test database (its schemas are dropped)."""
import importlib.util
import os
from unittest import mock

from harness.collector import db, directory_import

from harness.collector.directory_import import osm_contract, place_key, record_id, to_contract

spec = importlib.util.spec_from_file_location("yello_loop", os.path.join(os.path.dirname(__file__), "..", "scripts", "yello_loop.py"))
loop = importlib.util.module_from_spec(spec)
spec.loader.exec_module(loop)
CARD = {"company_id": "7", "company_name": "Al Noor Trading", "country": "AE", "city_slug": "abu_dhabi", "lat": "24.4",
        "lon": "54.4", "phone": "+971 2 555 4827", "tagline": "Steel pipes", "link": "https://www.yello.ae/company/7"}


def osm(number, name, lat, **more):
    return {"osm_type": "node", "osm_id": number, "country": "AE", "name": name, "kind": "shop=trade", "lat": lat,
            "lon": 54.4, **more}


def database(dsn):
    conn = db.connect(dsn)
    for schema in ("app", "work", "crawl", "staging", "core", "gold", "silver", "bronze", "analytics", "meta", "discovery"):
        conn.execute("DROP SCHEMA IF EXISTS " + schema + " CASCADE")
    db.init_schema(conn)

    def load(source, *records):
        with mock.patch.object(directory_import, "staged", lambda s: iter(records)):
            return directory_import.import_source(conn, source)

    def companies():
        return conn.execute("SELECT * FROM core.companies ORDER BY company_id").fetchall()

    counts = load("yello_ae", CARD, {**CARD, "company_id": "8", "company_name": "AL-NOOR TRADING", "lat": "24.4004"})
    assert "first_error" not in counts and len(companies()) == 1, counts      # same name and place: one company
    assert companies()[0]["source_count"] == 2
    assert load("yello_ae", CARD) == {"already_there": 1}                     # safe to repeat

    # OSM has the same place with a website: joins the Yello company and fills the domain
    counts = load("osm_businesses", osm(1, "Al Noor Trading", 24.4, website="https://alnoor-trading.ae"))
    rows = companies()
    assert "first_error" not in counts and len(rows) == 1 and rows[0]["domain"] == "alnoor-trading.ae", (counts, rows)

    # another company at another place that claims the same website: the domain stays with the first one
    load("yello_ae", {**CARD, "company_id": "9", "company_name": "Gulf Steel Works", "lat": "24.9"})
    counts = load("osm_businesses", osm(2, "Gulf Steel Works", 24.9, website="https://alnoor-trading.ae"))
    assert "first_error" not in counts, counts
    assert [r["domain"] for r in companies()] == ["alnoor-trading.ae", None], companies()
    assert conn.execute("SELECT status FROM core.enrichments").fetchall() == [{"status": "conflict"}]
    assert not conn.execute("SELECT 1 FROM staging.records WHERE record ? '_company_id'").fetchall()

    # the company at this place was rebuilt after the places were read: the record still gets in, by its own key
    real, gone = directory_import.pipeline.process_one, []

    def process_one(c, row):
        if "_company_id" in row["record"] and not gone:
            gone.append(1)
            return "company_gone"
        return real(c, row)

    with mock.patch.object(directory_import.pipeline, "process_one", process_one):
        counts = load("yello_ae", {**CARD, "company_id": "10", "company_name": "Gulf Steel Works", "lat": "24.9"})
    assert gone and "first_error" not in counts and "company_gone" not in counts, counts
    assert conn.execute("SELECT 1 FROM analytics.company_sources WHERE source_record_id = '10'").fetchone()
    conn.close()


def main():
    row = to_contract(CARD)
    assert (row["city"], row["lat"], row["source_record_id"]) == ("abu dhabi", 24.4, "7") and row["phone"]
    assert to_contract({**CARD, "lat": "51.5", "lon": "-0.1"}) is None                 # London: not in the UAE
    assert to_contract({**CARD, "lat": "1000", "lon": "14002"})["lat"] is None         # not a real point: kept, no map
    assert to_contract({**CARD, "lat": "", "lon": ""})["company_name"] == "Al Noor Trading"
    assert to_contract({**CARD, "phone": "+44 20 7946 0000"})["phone"] is None
    hotel = {"osm_type": "node", "osm_id": 5, "country": "SA", "name": "Hotel X", "kind": "tourism=hotel", "lat": 24.7, "lon": 46.7}
    assert osm_contract(hotel)["industry"] == "tourism=hotel" and osm_contract(hotel)["source_record_id"] == record_id(hotel) == "node/5"
    assert osm_contract({**hotel, "name": None}) is None and record_id(CARD) == "7"
    assert place_key("Al-Noor Trading", 24.4, 54.4) == place_key("AL NOOR TRADING", 24.4004, 54.4004)
    assert place_key("Al Noor Trading", 24.4, 54.4) != place_key("Al Noor Trading", 24.5, 54.4)
    assert place_key("ABC", 24.4, 54.4) is None and place_key("Al Noor", None, None) is None
    assert loop.verdict({"failed": ["https://x/2 (status 403)"], "errors": []}) == "refused"
    assert loop.verdict({"failed": ["https://x/2 (status 0)"], "errors": []}) == "retry"
    assert loop.verdict({"failed": ["https://x/2 (status 404)"], "errors": []}) == "done"
    assert loop.verdict({"failed": [], "errors": [], "blocked": False}) == "done" and loop.verdict(None) == "retry"
    if os.environ.get("JUSOOR_TEST_PG_DSN"):
        database(os.environ["JUSOOR_TEST_PG_DSN"])
    else:
        print("skip database part (set JUSOOR_TEST_PG_DSN to an empty test database)")
    print("test_directory_import: ok")


if __name__ == "__main__":
    main()
