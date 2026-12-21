"""
Tests for harness/ingest.py and the team part of warehouse/build.py.
Runs in a temporary data folder and a temporary warehouse file: the real data and warehouse are not touched.

    PYTHONPATH=. ../../.venv/Scripts/python.exe -m tests.test_ingest
"""
import json
import os
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from harness import config  # noqa: E402

TMP = tempfile.mkdtemp(prefix="jusoor_ingest_test_")
config.DATA_DIR = TMP
config.RAW_DIR = os.path.join(TMP, "raw")
config.REPORT_DIR = os.path.join(TMP, "reports")
config.STAGED_DIR = os.path.join(TMP, "staged")
config.SNAPSHOT_DIR = os.path.join(TMP, "snapshots")
config.WAREHOUSE_PATH = os.path.join(TMP, "test.duckdb")

from harness import ingest  # noqa: E402

FAIL = []


def check(cond, msg):
    print(("ok   " if cond else "FAIL ") + msg)
    if not cond:
        FAIL.append(msg)


def write(name, content):
    path = os.path.join(TMP, name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return path


# 1. messy CSV: other column names, semicolons, country names, bad rows
csv_path = write("team_export.csv",
    "Business Name;Country;Governorate;Tel 1;Web;Contact Email;Employees;Stage;Contact Person\n"
    "Nile Tech Solutions;Egypt;Cairo;02 2345 6789;www.niletech.com.eg/about;info@niletech.com.eg;45;SME;Ahmed Ali\n"
    "مطعم الشعلان;السعودية;الرياض;0593900392;https://instagram.com/shaalan;owner@gmail.com;;;\n"
    "Gulf Freight;UAE;Dubai;+971 4 550 5080;gulffreight.ae;sales@gulffreight.ae;1,200;series c;\n"
    ";Egypt;Cairo;0223456789;;;;;\n"
    "Old Kuwait Shop;Kuwait;Hawalli;2457009;;;;;\n"
    "Somewhere Co;Narnia;;;;;;;\n"
    "test;EG;;;;;;;\n")
r = ingest.ingest(csv_path, "sara", "csv_sample")
check(r["rows_in_file"] == 7, "csv: 7 rows read with ; delimiter")
check(r["accepted"] == 4 and r["rejected"] == 3, "csv: 4 accepted, 3 rejected (no name, bad country, placeholder)")
check("Contact Person" in r["dropped_columns"], "csv: personal column dropped, not stored")
check(r["column_mapping"].get("company_name") == "Business Name" and r["column_mapping"].get("city") == "Governorate",
      "csv: aliases mapped Business Name and Governorate")
rows = {json.loads(l)["company_name"]: json.loads(l) for l in open(os.path.join(config.RAW_DIR, "team_sara", "csv_sample.jsonl"), encoding="utf-8")}
nile = rows["Nile Tech Solutions"]
check(nile["phone"] == "+20223456789", "phone: Egyptian landline to E.164 (" + str(nile["phone"]) + ")")
check(nile["domain"] == "niletech.com.eg" and nile["website"] == "https://niletech.com.eg/about", "website: domain + https")
check(nile["head_count"] == "11-50" and nile["company_stage"] == "sme", "head_count band and stage cleaned")
sh = rows["مطعم الشعلان"]
check(sh["country"] == "SA" and sh["phone"] == "+966593900392", "Arabic country name and Saudi mobile")
check(sh["website"] is None and sh["email"] is None, "instagram website and gmail dropped")
gf = rows["Gulf Freight"]
check(gf["phone"] == "+97145505080" and gf["head_count"] == "1001-5000" and gf["company_stage"] == "series_c_plus",
      "UAE spaced phone, '1,200' employees, 'series c'")
check(rows["Old Kuwait Shop"]["phone"] is None, "old 7-digit Kuwait phone dropped")
check(os.path.exists(os.path.join(config.REPORT_DIR, "rejected_team_sara_csv_sample.jsonl")), "rejected rows written")

# 2. JSON object with rows + mapping defaults
json_path = write("crm.json", json.dumps({"rows": [
    {"id": 101, "name": "Kuwait Logistics Co", "phone": "22445566", "website": "kwlogistics.com.kw", "sector": "Logistics",
     "lat": 29.37, "lng": 47.98},
    {"id": 102, "name": "Riyadh Dental Center", "country": "SA", "cr": "1010123456", "phone": "+966 11 222 3333"},
    {"id": 102, "name": "Riyadh Dental Center", "country": "SA", "cr": "1010123456", "phone": "+966 11 222 3333"},
]}, ensure_ascii=False))
map_path = write("map.yaml", "defaults:\n  country: KW\n  source_url: team CRM\n")
r = ingest.ingest(json_path, "omar", "crm", mapping_path=map_path)
check(r["accepted"] == 2, "json: duplicate id kept once")
check(r["countries"] == {"KW": 1, "SA": 1}, "json: default country only fills missing values")
check(r["fields_filled"]["cr_or_700_number"] == 1 and r["fields_filled"]["lat"] == 1, "json: CR and lat/lon kept")

# 3. SQLite database file
db_path = os.path.join(TMP, "shops.db")
con = sqlite3.connect(db_path)
con.execute("CREATE TABLE businesses (company TEXT, country_code TEXT, city TEXT, email TEXT)")
con.execute("INSERT INTO businesses VALUES ('Doha Print House', 'QA', 'Doha', 'hello@dohaprint.qa'), ('Amman Bakery', 'jordan', 'Amman', NULL)")
con.commit()
con.close()
r = ingest.ingest(db_path, "lina", "shops_db")
check(r["accepted"] == 2 and r["countries"] == {"QA": 1, "JO": 1}, "sqlite: single table read, QA and JO accepted")

# 4. .sql dump
sql_path = write("dump.sql", "CREATE TABLE t (name TEXT, country TEXT, phone TEXT);\n"
                 "INSERT INTO t VALUES ('Manama Motors', 'Bahrain', '17001234');\n")
r = ingest.ingest(sql_path, "lina", "dump_sql", dry_run=True)
check(r["accepted"] == 1 and not os.path.exists(os.path.join(config.RAW_DIR, "team_lina", "dump_sql.jsonl")),
      ".sql dump read; dry run stores nothing")

# 5. bad inputs fail loudly
for bad, msg in [(write("x.xlsx", "x"), "excel refused with a clear message")]:
    try:
        ingest.ingest(bad, "sara", "xx")
        check(False, msg)
    except ValueError as e:
        check("CSV" in str(e), msg)
try:
    ingest.ingest(csv_path, "Sara Team", "x")
    check(False, "bad team name refused")
except ValueError:
    check(True, "bad team name refused")

# 6. warehouse: team rows reach the company tables in the agreed schema, one data level each
from warehouse import build  # noqa: E402
import duckdb  # noqa: E402

build.main()
db = duckdb.connect(config.WAREHOUSE_PATH, read_only=True)
cols = {lv: [c[0] for c in db.execute("DESCRIBE " + lv + ".companies").fetchall()] for lv in ("gold", "silver", "bronze")}
expected = ["company_id", "company_key", "normalized_name", "company_name", "country", "city", "industry",
            "cr_or_700_number", "trade_license_no", "domain", "website", "email", "phone", "company_stage", "head_count",
            "description", "address", "lat", "lon", "outreach_readiness", "signal_count", "source_count",
            "first_seen_at", "last_seen_at"]
check(cols["gold"] == cols["silver"] == cols["bronze"] == expected, "gold, silver and bronze .companies have the agreed columns in order")
n = db.execute("SELECT count(*) FROM analytics.companies").fetchone()[0]
check(n == 8, "8 team companies (4 csv + 2 json + 2 sqlite) -> " + str(n))
gf = db.execute("SELECT outreach_readiness, domain, phone FROM analytics.companies WHERE company_name = 'Gulf Freight'").fetchone()
check(gf == ("high", "gulffreight.ae", "+97145505080"), "outreach_readiness high when contact + domain + location")
rd = db.execute("SELECT cr_or_700_number, outreach_readiness FROM analytics.companies WHERE company_name = 'Riyadh Dental Center'").fetchone()
check(rd == ("1010123456", "medium"), "CR carried through; medium without domain")
lin = db.execute("SELECT count(*) FROM analytics.company_sources WHERE source LIKE 'team_%'").fetchone()[0]
check(lin == 8, "lineage rows for every team record")
rows = db.execute("SELECT company_name, data_level, phone IS NOT NULL OR email IS NOT NULL, industry IS NOT NULL, "
                  "description IS NOT NULL FROM analytics.companies").fetchall()
want = lambda contact, cat, desc: "gold" if contact and cat and desc else ("silver" if contact and cat else "bronze")
check(all(r[1] == want(r[2], r[3], r[4]) for r in rows), "each team company is in the level its data earns -> " +
      str(sorted((r[0], r[1]) for r in rows)))
check(db.execute("SELECT count(DISTINCT company_id) FROM analytics.companies").fetchone()[0] == 8, "no company is in two levels")
db.close()

print("\n" + ("ALL PASSED" if not FAIL else str(len(FAIL)) + " FAILED") + "   (temp folder: " + TMP + ")")
sys.exit(1 if FAIL else 0)
