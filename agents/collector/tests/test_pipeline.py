"""
Tests for the crawler insert pipeline: harness/pipeline.py (staging gate), the enforced company
schema, the three data levels (gold/silver/bronze .companies, one level per company, moving up when the
data improves), stable company ids and the swap-only-on-success build.
Runs in a temporary data folder and warehouse: the real data and warehouse are not touched.

    PYTHONPATH=. ../../.venv/Scripts/python.exe -m tests.test_pipeline
"""
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from harness import config  # noqa: E402

TMP = tempfile.mkdtemp(prefix="jusoor_pipeline_test_")
config.DATA_DIR = TMP
config.RAW_DIR = os.path.join(TMP, "raw")
config.STAGED_DIR = os.path.join(TMP, "staged")
config.REPORT_DIR = os.path.join(TMP, "reports")
config.SNAPSHOT_DIR = os.path.join(TMP, "snapshots")
config.WAREHOUSE_PATH = os.path.join(TMP, "wh", "test.duckdb")
config.SOURCES_FILE = os.path.join(TMP, "sources.yaml")

import duckdb  # noqa: E402

from harness import pipeline  # noqa: E402
sys.path.insert(0, os.path.join(ROOT, "warehouse"))
import build  # noqa: E402

FAIL = []


def check(cond, msg):
    print(("ok   " if cond else "FAIL ") + msg)
    if not cond:
        FAIL.append(msg)


with open(config.SOURCES_FILE, "w", encoding="utf-8") as f:
    f.write("""yello_ae:
  title: test crawler
  kind: module
  country: AE
  required_fields: [company_name, company_id]
  gate: true
""")

raw_dir = os.path.join(config.RAW_DIR, "yello_ae")
os.makedirs(raw_dir)
raw_file = os.path.join(raw_dir, "2026-12-13.jsonl")


def rec(i, name, **kw):
    r = {"company_id": i, "company_name": name, "country": "AE", "city_slug": "dubai", "address": "Dubai, UAE",
         "phone": None, "founded": None, "lat": None, "lon": None, "verified": False,
         "_source": "yello_ae", "_collected_at": "2026-12-13T08:00:00+00:00"}
    r.update(kw)
    return json.dumps(r, ensure_ascii=False)


# --- 1. staging gate -------------------------------------------------------------------------------
with open(raw_file, "w", encoding="utf-8") as f:
    f.write(rec(1, "Gulf Freight LLC", phone="+971 4 550 5080", lat=25.2, lon=55.3,
                tagline="Freight forwarding  and customs clearance in Dubai.") + "\n")
    f.write(rec(2, "Desert Rose Trading", lat=25.1, lon=55.2, tagline="Call +971 50 123 4567 for prices") + "\n")
    f.write(rec(3, "X") + "\n")                                         # not a name
    f.write(rec(4, "Wrong Place Co", lat=30.0, lon=31.2) + "\n")         # Cairo point for an AE company
    f.write(json.dumps({"company_name": "No Id Co", "country": "AE"}) + "\n")   # required company_id missing
    f.write(rec(6, "Half Written")[:20])                                 # crawler still writing this line
raw_before = open(raw_file, "rb").read()

out = pipeline.main(["stage"])
rep = json.load(open(os.path.join(config.REPORT_DIR, "stage_yello_ae.json"), encoding="utf-8"))
check(rep["read"] == 5 and rep["staged"] == 2 and rep["rejected"] == 3,
      "stage: 5 complete lines read, 2 staged, 3 rejected -> " + str((rep["read"], rep["staged"], rep["rejected"])))
check(open(raw_file, "rb").read() == raw_before, "stage never changes the raw file")
rej = [json.loads(l) for l in open(os.path.join(config.REPORT_DIR, "rejected_stage_yello_ae.jsonl"), encoding="utf-8")]
reasons = sorted(r for x in rej for r in x["_stage_reasons"])
check(any("company_name" in r for r in reasons) and "map position outside AE" in reasons
      and "missing required field: company_id" in reasons, "reject reasons recorded: " + str(reasons))

# the crawler finishes the half line and appends one more: only those are read next time
with open(raw_file, "a", encoding="utf-8") as f:
    f.write(rec(6, "Half Written")[20:] + "\n")
    f.write(rec(7, "Marina Logistics", lat=25.08, lon=55.14) + "\n")
pipeline.main(["stage"])
rep = json.load(open(os.path.join(config.REPORT_DIR, "stage_yello_ae.json"), encoding="utf-8"))
check(rep["read"] == 2 and rep["staged"] == 2, "second stage reads only the 2 new complete lines -> " + str(rep["read"]))
pipeline.main(["stage"])
rep = json.load(open(os.path.join(config.REPORT_DIR, "stage_yello_ae.json"), encoding="utf-8"))
check(rep["read"] == 0 and rep["totals"]["staged"] == 4, "third stage: nothing new; 4 staged in total")
staged = [json.loads(l) for l in open(os.path.join(config.STAGED_DIR, "yello_ae", "2026-12-13.jsonl"), encoding="utf-8")]
check(sorted(r["company_id"] for r in staged) == [1, 2, 6, 7], "staged rows are the 4 good ones")
check(pipeline.main(["stage", "--source", "not_gated"]) == 2, "an ungated source is refused")

# --- 2. warehouse reads staged rows only, company schema enforced ------------------------------------
build.main()
db = duckdb.connect(config.WAREHOUSE_PATH, read_only=True)
names = sorted(r[0] for r in db.execute("SELECT company_name FROM analytics.companies").fetchall())
check(names == ["Desert Rose Trading", "Gulf Freight LLC", "Half Written", "Marina Logistics"],
      "the company tables hold the staged companies only -> " + str(names))
check(db.execute("SELECT phone FROM analytics.companies WHERE company_name = 'Gulf Freight LLC'").fetchone()[0] == "+97145505080",
      "phone stored as E.164")
desc = dict(db.execute("SELECT company_name, description FROM analytics.companies").fetchall())
check(desc["Gulf Freight LLC"] == "Freight forwarding and customs clearance in Dubai.",
      "description filled from the Yello tagline, spaces cleaned -> " + repr(desc["Gulf Freight LLC"]))
check(desc["Desert Rose Trading"] is None, "a description with a phone number is dropped")
check(desc["Marina Logistics"] is None, "no tagline -> description stays empty")
cons = {r[0] for r in db.execute("SELECT constraint_type FROM duckdb_constraints() WHERE table_name = 'companies'").fetchall()}
check({"PRIMARY KEY", "UNIQUE", "CHECK", "NOT NULL"} <= cons, "the company tables have PK, UNIQUE, CHECK and NOT NULL rules")
ids1 = dict(db.execute("SELECT company_name, company_id FROM analytics.companies").fetchall())
# data levels: same columns in all three tables, each company in exactly one
level_cols = {lv: [r[0] for r in db.execute("DESCRIBE " + lv + ".companies").fetchall()] for lv in ("gold", "silver", "bronze")}
check(level_cols["gold"] == level_cols["silver"] == level_cols["bronze"], "gold, silver and bronze .companies have the same columns")
per_level = sum(db.execute("SELECT count(*) FROM " + lv + ".companies").fetchone()[0] for lv in ("gold", "silver", "bronze"))
check(per_level == 4 and db.execute("SELECT count(DISTINCT company_id) FROM analytics.companies").fetchone()[0] == 4,
      "every company is in exactly one level")
check({r[0] for r in db.execute("SELECT data_level FROM analytics.companies").fetchall()} == {"bronze"},
      "Yello companies (no category) are bronze")
db.close()

# the level rule itself, on every combination of contact / category / description
lv = duckdb.connect(":memory:")
lv.execute("CREATE TABLE t (phone VARCHAR, email VARCHAR, industry VARCHAR, description VARCHAR, want VARCHAR)")
lv.execute("""INSERT INTO t VALUES
    ('+97145505080', NULL, 'Logistics', 'Freight forwarding in Dubai.', 'gold'),
    (NULL, 'a@b.com', 'Logistics', 'Freight forwarding in Dubai.', 'gold'),
    ('+97145505080', NULL, 'Logistics', NULL, 'silver'),
    ('+97145505080', NULL, NULL, 'Freight forwarding in Dubai.', 'bronze'),
    (NULL, NULL, 'Logistics', 'Freight forwarding in Dubai.', 'bronze'),
    (NULL, NULL, NULL, NULL, 'bronze')""")
got = lv.execute("SELECT want, " + build.LEVEL_SQL + " FROM t").fetchall()
check(all(w == g for w, g in got), "level rule: gold = contact + category + description, silver = contact + category -> " + str(got))
lv.close()

con = duckdb.connect(":memory:")
with open(os.path.join(ROOT, "schema", "warehouse_companies.sql"), encoding="utf-8") as f:
    ddl = f.read()
con.execute("CREATE SCHEMA gold")
con.execute(ddl.replace("{level}", "gold"))
good = ("1, 'd:a.com|AE', 'acme', 'Acme', 'AE', 'Dubai', NULL, NULL, NULL, 'a.com', 'https://a.com', NULL, '+97145505080', "
        "NULL, '11-50', NULL, NULL, 25.2, 55.3, 'high', 0, 1, '2026-12-13T08:00:00Z', '2026-12-13T08:00:00Z'")
con.execute("INSERT INTO gold.companies VALUES (" + good + ")")
bad = {
    "phone not E.164": good.replace("'+97145505080'", "'045505080'"),
    "country out of scope": good.replace("'AE', 'Dubai'", "'US', 'Dubai'"),
    "domain not a host": good.replace("'a.com', 'https", "'not a domain', 'https"),
    "head_count not a band": good.replace("'11-50'", "'about 20'"),
    "lat out of range": good.replace("25.2, 55.3", "125.2, 55.3"),
    "duplicate company_id": good.replace("'d:a.com|AE'", "'d:b.com|AE'"),
    "duplicate company_key": good.replace("1, 'd:a.com|AE'", "2, 'd:a.com|AE'"),
    "missing company_name": good.replace("'acme', 'Acme'", "'acme', NULL"),
    "description too short": good.replace("'11-50', NULL", "'11-50', 'shop'"),
}
for what, values in bad.items():
    try:
        con.execute("INSERT INTO gold.companies VALUES (" + values + ")")
        check(False, "the table refuses a row with " + what)
    except duckdb.Error:
        check(True, "the table refuses a row with " + what)

# --- 3. stable ids and new companies ----------------------------------------------------------------
with open(raw_file, "a", encoding="utf-8") as f:
    f.write(rec(8, "Aardvark Shipping", lat=25.3, lon=55.4) + "\n")   # sorts first by key: must not shift others
pipeline.main(["stage"])
build.main()
db = duckdb.connect(config.WAREHOUSE_PATH, read_only=True)
ids2 = dict(db.execute("SELECT company_name, company_id FROM analytics.companies").fetchall())
db.close()
check(all(ids2[n] == i for n, i in ids1.items()), "existing companies keep their company_id after new inserts")
check(ids2.get("Aardvark Shipping") == max(ids1.values()) + 1, "a new company gets the next id")

# --- 3b. a company moves UP a level when a later run brings better data -------------------------------
team_dir = os.path.join(config.RAW_DIR, "team_test")
os.makedirs(team_dir)


def team_row(i, **kw):
    r = {"_submission": "s1", "source_record_id": i, "company_name": "Nile Pharma", "normalized_name": "nile pharma",
         "industry": "Pharmacy", "country": "EG", "city": "Cairo", "address": None, "lat": None, "lon": None,
         "domain": None, "phone": None, "email": "info@nilepharma.com", "cr_or_700_number": None,
         "trade_license_no": None, "website": None, "company_stage": None, "head_count": None, "description": None,
         "collected_at": "2026-12-13T08:00:00Z"}
    r.update(kw)
    return json.dumps(r, ensure_ascii=False) + "\n"


with open(os.path.join(team_dir, "s1.jsonl"), "w", encoding="utf-8") as f:
    f.write(team_row(1))
build.main()
db = duckdb.connect(config.WAREHOUSE_PATH, read_only=True)
first = db.execute("SELECT company_id, data_level FROM analytics.companies WHERE company_name = 'Nile Pharma'").fetchall()
db.close()
check(len(first) == 1 and first[0][1] == "silver", "contact + category, no description -> silver -> " + str(first))
with open(os.path.join(team_dir, "s1.jsonl"), "a", encoding="utf-8") as f:
    f.write(team_row(2, description="Pharmaceutical wholesaler serving hospitals in Cairo."))
build.main()
db = duckdb.connect(config.WAREHOUSE_PATH, read_only=True)
second = db.execute("SELECT company_id, data_level FROM analytics.companies WHERE company_name = 'Nile Pharma'").fetchall()
moves = db.execute("SELECT company_id, from_level, to_level, direction FROM analytics.level_changes").fetchall()
in_silver = db.execute("SELECT count(*) FROM silver.companies WHERE company_name = 'Nile Pharma'").fetchone()[0]
lead = db.execute("SELECT data_level FROM analytics.lead_view WHERE company_name = 'Nile Pharma'").fetchone()
db.close()
check(len(second) == 1 and second[0] == (first[0][0], "gold"), "a description arrives -> moves up to gold, same company_id -> " + str(second))
check(in_silver == 0, "after moving up it is no longer in silver")
check(moves == [(first[0][0], "silver", "gold", "up")], "analytics.level_changes records the move -> " + str(moves))
check(lead == ("gold",), "lead_view shows the data level")

# --- 4. a failed build leaves the live warehouse as it was --------------------------------------------
live_before = open(config.WAREHOUSE_PATH, "rb").read()
real = build.build_companies
build.build_companies = lambda db: (_ for _ in ()).throw(RuntimeError("simulated failure"))
try:
    build.main()
    check(False, "a failing build raises")
except RuntimeError:
    check(True, "a failing build raises")
build.build_companies = real
check(open(config.WAREHOUSE_PATH, "rb").read() == live_before, "the live warehouse file is unchanged after a failed build")
check(not os.path.exists(config.WAREHOUSE_PATH + ".building"), "the half-built file is removed")

print("\n" + ("ALL PASSED" if not FAIL else str(len(FAIL)) + " FAILED") + "   (temp folder: " + TMP + ")")
sys.exit(1 if FAIL else 0)
