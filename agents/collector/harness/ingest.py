"""
Team data intake: one command that forces any file into the Jusoor company contract.

    python -m harness.ingest --file FILE --team NAME --source NAME [--mapping MAP.yaml] [--table T] [--dry-run]

Reads   CSV, TSV, TXT (delimited), JSON (array or {"rows": [...]}), JSONL, Parquet,
        SQLite / DuckDB database files (--table or a query in the mapping), and .sql dump files
        that SQLite can run (CREATE TABLE + INSERT).
Writes  data/raw/team_<team>/<source>.jsonl            accepted rows, contract shape (replaces the
                                                       previous submission of the same source)
        data/reports/rejected_team_<team>_<source>.jsonl   rejected rows with reasons
        data/reports/ingest_team_<team>_<source>.json      the report (also printed)
        data/submissions/<team>/<source>/<time>_<file>     the original file, as received

The contract is schema/company_record.schema.json. Required: company_name, country.
Values are cleaned (country names -> codes, phone -> E.164, website -> domain, head count -> band).
A value that cannot be cleaned is dropped with a warning; a row whose required field fails is rejected.
Columns that are not in the contract are dropped and listed in the report: they are never stored.
warehouse/build.py picks up every data/raw/team_* folder on its next run.
"""

import argparse
import csv
import datetime
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from harness import config  # noqa: E402

FIELDS = ["source_record_id", "company_name", "country", "city", "address", "lat", "lon", "industry",
          "cr_or_700_number", "trade_license_no", "website", "domain", "email", "phone", "company_stage",
          "head_count", "description", "source_url", "collected_at"]

# header (lower case, letters/digits only) -> contract field. First match wins.
ALIASES = {
    "company_name": ["companyname", "company", "name", "businessname", "business", "tradename", "trade_name",
                     "nameen", "englishname", "namear", "arabicname", "legalname", "establishmentname", "organization",
                     "organisation", "orgname", "title", "اسمالشركة", "الاسم", "اسمالمنشأة"],
    "country": ["country", "countrycode", "countryiso", "iso2", "nation", "الدولة", "البلد"],
    "city": ["city", "town", "governorate", "emirate", "region", "area", "locality", "المدينة", "المحافظة"],
    "address": ["address", "streetaddress", "fulladdress", "location", "addressline", "addressline1", "العنوان"],
    "lat": ["lat", "latitude", "y"],
    "lon": ["lon", "lng", "long", "longitude", "x"],
    "industry": ["industry", "sector", "category", "activity", "businessactivity", "naics", "isic", "النشاط", "القطاع"],
    "cr_or_700_number": ["cr", "crnumber", "commercialregistration", "commercialregister", "unifiednumber", "700number",
                         "السجلالتجاري"],
    "trade_license_no": ["tradelicense", "tradelicenseno", "tradelicensenumber", "licenseno", "licensenumber", "license",
                         "licence", "licenceno", "dednumber", "mocilicense", "الرخصة"],
    "website": ["website", "web", "url", "site", "homepage", "websiteurl", "الموقع"],
    "domain": ["domain", "companydomain"],
    "email": ["email", "emailaddress", "mail", "companyemail", "contactemail", "البريد", "البريدالإلكتروني"],
    "phone": ["phone", "phonenumber", "telephone", "tel", "tel1", "mobile", "landline", "contactnumber", "phone1",
              "الهاتف", "التليفون"],
    "company_stage": ["companystage", "stage", "fundingstage"],
    "head_count": ["headcount", "employees", "employeecount", "numberofemployees", "staff", "size", "companysize",
                   "عددالموظفين"],
    "description": ["description", "about", "summary", "overview", "tagline", "الوصف"],
    "source_record_id": ["sourcerecordid", "id", "recordid", "placeid", "uid", "uuid", "key"],
    "source_url": ["sourceurl", "source", "link", "pageurl"],
    "collected_at": ["collectedat", "scrapedat", "date", "updatedat", "lastupdated", "createdat", "timestamp"],
}

COUNTRIES = {
    "EG": ["eg", "egy", "egypt", "مصر", "arab republic of egypt"],
    "SA": ["sa", "sau", "ksa", "saudi", "saudi arabia", "kingdom of saudi arabia", "السعودية", "المملكة العربية السعودية"],
    "AE": ["ae", "are", "uae", "u.a.e", "united arab emirates", "emirates", "الإمارات", "الامارات"],
    "KW": ["kw", "kwt", "kuwait", "الكويت"],
    "BH": ["bh", "bhr", "bahrain", "البحرين"],
    "QA": ["qa", "qat", "qatar", "قطر"],
    "OM": ["om", "omn", "oman", "sultanate of oman", "عمان", "عُمان"],
    "JO": ["jo", "jor", "jordan", "الأردن", "الاردن"],
    "MENA": ["mena", "gcc", "middle east"],
}
COUNTRY_LOOKUP = {alias: code for code, names in COUNTRIES.items() for alias in names}

# country code, allowed national number lengths (without the leading 0)
PHONE_RULES = {"EG": ("20", (8, 9, 10)), "SA": ("966", (8, 9)), "AE": ("971", (8, 9)), "KW": ("965", (8,)),
               "BH": ("973", (8,)), "QA": ("974", (8,)), "OM": ("968", (8,)), "JO": ("962", (8, 9))}
CODE_LENGTHS = {code: lengths for code, lengths in PHONE_RULES.values()}

STAGES = {"pre_seed": ["preseed", "pre_seed", "pre-seed", "idea"], "seed": ["seed"],
          "series_a": ["seriesa", "series_a", "a"], "series_b": ["seriesb", "series_b", "b"],
          "series_c_plus": ["seriesc", "seriesd", "seriese", "series_c_plus", "seriescplus", "late", "latestage"],
          "growth": ["growth", "scaleup", "scale_up"], "public": ["public", "listed", "ipo"],
          "sme": ["sme", "small", "smallbusiness", "medium", "msme"], "enterprise": ["enterprise", "large", "corporate"],
          "government": ["government", "gov", "governmental", "public_sector"],
          "non_profit": ["nonprofit", "non_profit", "ngo", "charity", "npo"]}
STAGE_LOOKUP = {re.sub(r"[^a-z0-9]", "", a): s for s, names in STAGES.items() for a in names}
BANDS = [(10, "1-10"), (50, "11-50"), (200, "51-200"), (500, "201-500"), (1000, "501-1000"), (5000, "1001-5000")]
BAND_SET = {b for _, b in BANDS} | {"5001+"}
PLACEHOLDER_NAMES = {"test", "n/a", "na", "null", "none", "-", "--", "unknown", "tbd", "xxx", "no name", "untitled"}
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
NAME_RE = re.compile(r"^[a-z0-9_]{2,40}$")


def load_host_lists():
    # same lists the warehouse uses, so a team row is judged like a scraped one
    from warehouse import build
    import ast
    return set(build.NOT_COMPANY_HOSTS), set(ast.literal_eval(build.FREEMAIL))


NOT_COMPANY_HOSTS, FREEMAIL = load_host_lists()
NOT_COMPANY_HOSTS |= {"lnk.bio", "qr.page"}          # link pages shared by many businesses, not a company site


def header_key(name):
    return re.sub(r"[^0-9a-z؀-ۿ]", "", str(name).strip().lower())


def normalize_name(name):
    # same as NAME_NORM in warehouse/build.py
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9؀-ۿ]+", " ", name.lower())).strip()


def text(value):
    if value is None:
        return None
    if isinstance(value, float) and value != value:
        return None
    s = re.sub(r"\s+", " ", str(value)).strip()
    return s or None


# ---------- readers: every format becomes a list of dicts ----------

def read_rows(path, table=None, query=None):
    ext = os.path.splitext(path)[1].lower()
    if ext in (".csv", ".tsv", ".txt"):
        with open(path, "rb") as f:
            raw = f.read()
        for enc in ("utf-8-sig", "cp1256", "latin-1"):
            try:
                data = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        sample = data[:20000]
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel_tab if ext == ".tsv" else csv.excel
        return list(csv.DictReader(io.StringIO(data), dialect=dialect))
    if ext == ".jsonl" or ext == ".ndjson":
        rows = []
        with open(path, encoding="utf-8-sig") as f:
            for line in f:
                if line.strip():
                    rows.append(json.loads(line))
        return rows
    if ext == ".json":
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
        if isinstance(data, dict):
            for key in ("rows", "data", "records", "results", "items", "companies"):
                if isinstance(data.get(key), list):
                    return data[key]
            raise ValueError("JSON object has no rows/data/records/results/items/companies list")
        return data
    if ext == ".parquet":
        import duckdb
        con = duckdb.connect()
        cur = con.execute("SELECT * FROM read_parquet(?)", [path])
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]
    if ext in (".db", ".sqlite", ".sqlite3"):
        con = sqlite3.connect("file:" + path + "?mode=ro", uri=True)
        return sql_rows(con, table, query)
    if ext == ".duckdb":
        import duckdb
        con = duckdb.connect(path, read_only=True)
        if not query:
            if not table:
                names = [r[0] for r in con.execute("SHOW TABLES").fetchall()]
                raise ValueError("database has tables " + str(names) + ": pass --table or a query in the mapping")
            query = 'SELECT * FROM "' + table.replace('"', '') + '"'
        cur = con.execute(query)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]
    if ext == ".sql":
        con = sqlite3.connect(":memory:")
        with open(path, encoding="utf-8-sig") as f:
            script = f.read()
        try:
            con.executescript(script)
        except sqlite3.Error as e:
            raise ValueError("this .sql dump is not in a form SQLite can run (" + str(e) + "). "
                             "Export the table as CSV or JSON instead (see docs/data_submission_guide.md).")
        return sql_rows(con, table, query)
    if ext in (".xlsx", ".xls"):
        raise ValueError("Excel files are not read directly: save the sheet as CSV UTF-8 and submit that.")
    raise ValueError("unsupported file type " + ext)


def sql_rows(con, table, query):
    if not query:
        names = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')").fetchall()]
        if not table:
            if len(names) != 1:
                raise ValueError("database has tables " + str(names) + ": pass --table or a query in the mapping")
            table = names[0]
        query = 'SELECT * FROM "' + table.replace('"', '') + '"'
    cur = con.execute(query)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


# ---------- field cleaners: return (value, warning or None) ----------

def clean_country(v):
    s = text(v)
    if not s:
        return None, None
    code = COUNTRY_LOOKUP.get(s.lower().strip(" ."))
    return (code, None) if code else (None, "country not recognised: " + s[:40])


def clean_host(v):
    s = text(v)
    if not s:
        return None
    s = re.sub(r"^(https?://)?(www\.|m\.)?", "", s.lower())
    s = re.split(r"[/?#:\s]", s)[0].strip(".")
    return s if re.match(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$", s) else None


def is_company_host(host):
    return host and host not in NOT_COMPANY_HOSTS and not any(host.endswith("." + h) for h in NOT_COMPANY_HOSTS)


def clean_website(v):
    s = text(v)
    if not s:
        return None, None, None
    host = clean_host(s)
    if not host:
        return None, None, "website not a valid address: " + s[:60]
    if not is_company_host(host):
        return None, None, "website is a social/link page, not a company site: " + host
    path = re.sub(r"^(https?://)?[^/]+", "", s.strip())
    return "https://" + host + (path if path not in ("", "/") else ""), host, None


def clean_email(v):
    s = text(v)
    if not s:
        return None, None
    s = s.lower().replace("mailto:", "").strip()
    if not EMAIL_RE.match(s):
        return None, "email not valid: " + s[:60]
    dom = s.split("@")[1]
    if dom in FREEMAIL or re.search(r"(^|\.)(edu|ac)(\.[a-z]{2})?$", dom):
        return None, "email dropped (freemail/university, may be personal)"
    return s, None


def clean_phone(v, country):
    s = text(v)
    if not s:
        return None, None
    s = re.split(r"\s*(?:/|,|;|\bor\b|\bext\b|x\d)", s)[0]  # first number only
    explicit = s.strip().startswith("+") or s.strip().startswith("00")
    d = re.sub(r"\D", "", s)
    if d.startswith("00"):
        d = d[2:]
    if explicit:
        for code, lengths in CODE_LENGTHS.items():
            if d.startswith(code) and len(d) - len(code) in lengths:
                return "+" + d, None
        if 8 <= len(d) <= 15:
            return "+" + d, None  # foreign number: keep as given
        return None, "phone not valid: " + s[:30]
    rule = PHONE_RULES.get(country)
    if not rule:
        return None, "phone without +country code for country " + str(country)
    code, lengths = rule
    if d.startswith(code) and len(d) - len(code) in lengths:
        return "+" + d, None
    if d.startswith("0"):
        d = d[1:]
    if len(d) in lengths:
        return "+" + code + d, None
    if country == "KW" and len(d) == 7:
        return None, "phone is an old 7-digit Kuwait number"
    return None, "phone length wrong for " + country + ": " + s[:30]


def clean_coord(v, low, high):
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    try:
        f = float(str(v).replace(",", "."))
    except ValueError:
        return None
    return f if low <= f <= high and f != 0 else None


def clean_head_count(v):
    s = text(v)
    if not s:
        return None, None
    t = s.replace(",", "").replace(" ", "").lower()
    if t in BAND_SET:
        return t, None
    if t in ("5000+", "5001+", "10000+", ">5000"):
        return "5001+", None
    m = re.match(r"^(\d+)(?:-(\d+))?\+?$", t)
    if not m:
        return None, "head_count not a number or band: " + s[:30]
    n = int(m.group(2) or m.group(1))
    if n < 1:
        return None, "head_count must be at least 1"
    for top, band in BANDS:
        if n <= top:
            return band, None
    return "5001+", None


def clean_stage(v):
    s = text(v)
    if not s:
        return None, None
    stage = STAGE_LOOKUP.get(re.sub(r"[^a-z0-9]", "", s.lower()))
    return (stage, None) if stage else (None, "company_stage not in the allowed list: " + s[:30])


def clean_datetime(v, now):
    s = text(v)
    if not s:
        return now, None
    try:
        d = datetime.datetime.fromisoformat(s.replace("Z", "+00:00").replace("/", "-"))
    except ValueError:
        return now, "collected_at not ISO 8601 (used ingest time): " + s[:30]
    if d.tzinfo is None:
        d = d.replace(tzinfo=datetime.timezone.utc)
    d = d.astimezone(datetime.timezone.utc)
    if d > datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=1):
        return now, "collected_at in the future (used ingest time)"
    return d.strftime("%Y-%m-%dT%H:%M:%SZ"), None


def clean_row(raw, now):
    """raw: dict with contract keys. Returns (record or None, reasons, warnings)."""
    warnings, reasons = [], []
    rec = {}
    name = text(raw.get("company_name"))
    if not name or len(name) < 2 or name.lower() in PLACEHOLDER_NAMES or not re.search(r"[A-Za-z؀-ۿ]", name):
        reasons.append("company_name missing or not a name")
    elif len(name) > 300:
        reasons.append("company_name longer than 300 characters")
    country, w = clean_country(raw.get("country"))
    if not country:
        reasons.append(w or "country missing")
    if reasons:
        return None, reasons, warnings
    rec["company_name"] = name
    rec["normalized_name"] = normalize_name(name)
    if not rec["normalized_name"]:
        return None, ["company_name has no letters or digits"], warnings
    rec["country"] = country
    for f, limit in (("city", 100), ("address", 500), ("industry", 200), ("trade_license_no", 50), ("description", 2000),
                     ("source_url", 1000)):
        val = text(raw.get(f))
        if val and len(val) > limit:
            warnings.append(f + " cut to " + str(limit) + " characters")
            val = val[:limit]
        rec[f] = val
    lat, lon = clean_coord(raw.get("lat"), -90, 90), clean_coord(raw.get("lon"), -180, 180)
    if (raw.get("lat") not in (None, "") or raw.get("lon") not in (None, "")) and (lat is None or lon is None):
        warnings.append("lat/lon not valid, dropped")
        lat = lon = None
    rec["lat"], rec["lon"] = lat, lon
    cr = text(raw.get("cr_or_700_number"))
    if cr:
        digits = re.sub(r"\D", "", cr)
        if country != "SA":
            warnings.append("cr_or_700_number given for a non-Saudi company, dropped")
            cr = None
        elif len(digits) != 10:
            warnings.append("cr_or_700_number must be 10 digits, dropped")
            cr = None
        else:
            cr = digits
    rec["cr_or_700_number"] = cr
    website, host, w = clean_website(raw.get("website"))
    if w:
        warnings.append(w)
    dom = clean_host(raw.get("domain"))
    if raw.get("domain") and not is_company_host(dom):
        warnings.append("domain not valid or a social site, dropped")
        dom = None
    rec["domain"] = host or dom
    rec["website"] = website or ("https://" + dom if dom and is_company_host(dom) else None)
    email, w = clean_email(raw.get("email"))
    if w:
        warnings.append(w)
    rec["email"] = email
    if not rec["domain"] and email and is_company_host(email.split("@")[1]):
        rec["domain"] = email.split("@")[1]  # a company mailbox tells us the domain
    phone, w = clean_phone(raw.get("phone"), country)
    if w:
        warnings.append(w)
    rec["phone"] = phone
    rec["company_stage"], w = clean_stage(raw.get("company_stage"))
    if w:
        warnings.append(w)
    rec["head_count"], w = clean_head_count(raw.get("head_count"))
    if w:
        warnings.append(w)
    rec["collected_at"], w = clean_datetime(raw.get("collected_at"), now)
    if w:
        warnings.append(w)
    rid = text(raw.get("source_record_id"))
    if not rid:
        basis = "|".join([rec["normalized_name"], country, (rec["city"] or "").lower(), rec["phone"] or ""])
        rid = "h:" + hashlib.md5(basis.encode("utf-8")).hexdigest()
    rec["source_record_id"] = rid[:200]
    return rec, [], warnings


def build_mapping(columns, mapping):
    """Return {contract_field: input_column} and the list of dropped input columns."""
    explicit = (mapping or {}).get("columns") or {}
    chosen = {}
    for field, col in explicit.items():
        if field not in FIELDS:
            raise ValueError("mapping names unknown contract field: " + field)
        if col not in columns:
            raise ValueError("mapping column not in the file: " + str(col) + " (file has " + str(columns) + ")")
        chosen[field] = col
    keyed = {header_key(c): c for c in columns}
    for field in FIELDS:
        if field in chosen:
            continue
        for alias in [field.replace("_", "")] + ALIASES.get(field, []):
            col = keyed.get(header_key(alias))
            if col is not None and col not in chosen.values():
                chosen[field] = col
                break
    dropped = [c for c in columns if c not in chosen.values()]
    return chosen, dropped


def ingest(path, team, source, mapping_path=None, table=None, dry_run=False):
    if not NAME_RE.match(team) or not NAME_RE.match(source):
        raise ValueError("--team and --source must be 2-40 characters: a-z, 0-9, _")
    mapping = {}
    if mapping_path:
        import yaml
        with open(mapping_path, encoding="utf-8") as f:
            mapping = yaml.safe_load(f) or {}
    rows = read_rows(path, table or mapping.get("table"), mapping.get("query"))
    if not rows:
        raise ValueError("the file has no rows")
    columns = list(rows[0].keys())
    for r in rows[1:200]:
        for k in r.keys():
            if k not in columns:
                columns.append(k)
    chosen, dropped = build_mapping(columns, mapping)
    defaults = mapping.get("defaults") or {}
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    accepted, rejected = {}, []
    reasons_count, warnings_count = Counter(), Counter()
    for i, row in enumerate(rows, start=1):
        raw = {f: row.get(col) for f, col in chosen.items()}
        for f, v in defaults.items():
            if f in FIELDS and text(raw.get(f)) is None:
                raw[f] = v
        rec, reasons, warnings = clean_row(raw, now)
        for w in warnings:
            warnings_count[re.sub(r":.*$", "", w)] += 1
        if rec is None:
            for r in reasons:
                reasons_count[re.sub(r":.*$", "", r)] += 1
            rejected.append({"row": i, "reasons": reasons, "values": {k: text(v) for k, v in raw.items()}})
            continue
        rec["_source"] = "team_" + team
        rec["_submission"] = source
        rec["_file"] = os.path.basename(path)
        rec["_ingested_at"] = now
        if rec["source_record_id"] in accepted:
            warnings_count["duplicate source_record_id in file (last row kept)"] += 1
        accepted[rec["source_record_id"]] = rec
    good = list(accepted.values())
    fill = {f: sum(1 for r in good if r.get(f)) for f in
            ["city", "address", "lat", "industry", "cr_or_700_number", "trade_license_no", "domain", "email", "phone",
             "company_stage", "head_count", "description"]}
    report = {
        "team": team, "source": source, "file": os.path.basename(path), "ingested_at": now, "dry_run": dry_run,
        "rows_in_file": len(rows), "accepted": len(good), "rejected": len(rejected),
        "column_mapping": chosen, "dropped_columns": dropped,
        "reject_reasons": dict(reasons_count.most_common()), "warnings": dict(warnings_count.most_common()),
        "fields_filled": fill,
        "countries": dict(Counter(r["country"] for r in good).most_common()),
        "rejected_examples": rejected[:5],
    }
    if "company_name" not in chosen:
        report["error"] = "no column could be used as company_name: add a mapping (see schema/mapping_example.yaml)"
    if not dry_run and good:
        out_dir = os.path.join(config.RAW_DIR, "team_" + team)
        os.makedirs(out_dir, exist_ok=True)
        tmp = os.path.join(out_dir, source + ".jsonl.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            for r in good:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        os.replace(tmp, os.path.join(out_dir, source + ".jsonl"))
        os.makedirs(config.REPORT_DIR, exist_ok=True)
        with open(os.path.join(config.REPORT_DIR, "rejected_team_" + team + "_" + source + ".jsonl"), "w", encoding="utf-8") as f:
            for r in rejected:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        keep = os.path.join(config.DATA_DIR, "submissions", team, source)
        os.makedirs(keep, exist_ok=True)
        shutil.copy2(path, os.path.join(keep, now.replace(":", "") + "_" + os.path.basename(path)))
        with open(os.path.join(config.REPORT_DIR, "ingest_team_" + team + "_" + source + ".json"), "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=1)
    return report


# ---- buying signals: one row = one dated piece of evidence about one company ----
SIGNAL_FIELDS = ["source_record_id", "company_ref", "company_name", "country", "signal_type", "signal_title",
                 "signal_evidence", "signal_date", "source_name", "upstream_record_id", "source_url", "collected_at"]
SIGNAL_ALIASES = {"source_record_id": ["signal_id", "id"], "company_ref": ["company_id", "company_ref"],
                  "upstream_record_id": ["source_record_id"], "signal_evidence": ["evidence"],
                  "signal_title": ["title"], "signal_type": ["type"], "source_name": ["source"]}
SIGNAL_TYPE_RE = re.compile(r"^[a-z][a-z0-9_]{1,59}$")


def clean_signal_date(v):
    """A date as YYYY-MM-DD, YYYY-MM or YYYY (as precise as the input); None when not a date."""
    s = text(v)
    if not s or s.lower() in ("none", "null"):
        return None
    s = s.strip()
    for fmt, out in (("%Y-%m-%d", "%Y-%m-%d"), ("%b %d, %Y", "%Y-%m-%d"), ("%B %d, %Y", "%Y-%m-%d"),
                     ("%d %b %Y", "%Y-%m-%d"), ("%d/%m/%Y", "%Y-%m-%d"), ("%Y-%m", "%Y-%m"), ("%Y", "%Y")):
        try:
            return datetime.datetime.strptime(s[:10] if fmt == "%Y-%m-%d" else s, fmt).strftime(out)
        except ValueError:
            continue
    return None


def clean_signal_row(raw, now):
    reasons, warnings = [], []
    name = text(raw.get("company_name"))
    country, w = clean_country(raw.get("country"))
    ref = text(raw.get("company_ref"))
    if not ref and not name:
        reasons.append("signal has no company_ref and no company_name")
    if not country:
        reasons.append(w or "country missing")
    stype = (text(raw.get("signal_type")) or "").lower().replace(" ", "_").replace("-", "_")
    if not SIGNAL_TYPE_RE.match(stype):
        reasons.append("signal_type missing or not snake_case")
    if reasons:
        return None, reasons, warnings
    rec = {"company_ref": ref, "company_name": name, "country": country, "signal_type": stype}
    for f, limit in (("signal_title", 500), ("signal_evidence", 2000), ("source_name", 200),
                     ("upstream_record_id", 200), ("source_url", 1000)):
        val = text(raw.get(f))
        if val and len(val) > limit:
            warnings.append(f + " cut to " + str(limit) + " characters")
            val = val[:limit]
        rec[f] = val
    rec["signal_date"] = clean_signal_date(raw.get("signal_date"))
    if rec["signal_date"] is None and text(raw.get("signal_date")) not in (None, "None", "null"):
        warnings.append("signal_date not a date, kept empty")
    rec["collected_at"], w = clean_datetime(raw.get("collected_at"), now)
    if w:
        warnings.append(w)
    rid = text(raw.get("source_record_id"))
    if not rid:
        basis = "|".join([ref or "", name or "", stype, rec["signal_title"] or "", rec["signal_date"] or ""])
        rid = "h:" + hashlib.md5(basis.encode("utf-8")).hexdigest()
    rec["source_record_id"] = rid[:200]
    return rec, [], warnings


def ingest_signals(path, team, source, company_source, mapping_path=None, table=None, dry_run=False):
    """Signals refer to rows of an earlier company submission of the same team (company_ref = its source_record_id)."""
    if not NAME_RE.match(team) or not NAME_RE.match(source) or not NAME_RE.match(company_source):
        raise ValueError("--team, --source and --companies must be 2-40 characters: a-z, 0-9, _")
    mapping = {}
    if mapping_path:
        import yaml
        with open(mapping_path, encoding="utf-8") as f:
            mapping = yaml.safe_load(f) or {}
    rows = read_rows(path, table or mapping.get("table"), mapping.get("query"))
    if not rows:
        raise ValueError("the file has no rows")
    columns = list(rows[0].keys())
    explicit = mapping.get("columns") or {}
    keyed = {header_key(c): c for c in columns}
    chosen = {}
    for field in SIGNAL_FIELDS:
        if field in explicit:
            chosen[field] = explicit[field]
            continue
        for alias in [field] + SIGNAL_ALIASES.get(field, []):
            col = keyed.get(header_key(alias))
            if col is not None and col not in chosen.values() and col not in explicit.values():
                chosen[field] = col
                break
    dropped = [c for c in columns if c not in chosen.values()]
    known = set()
    comp_file = os.path.join(config.RAW_DIR, "team_" + team, company_source + ".jsonl")
    if os.path.exists(comp_file):
        with open(comp_file, encoding="utf-8") as f:
            for line in f:
                known.add(json.loads(line)["source_record_id"])
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    accepted, rejected = {}, []
    reasons_count, warnings_count = Counter(), Counter()
    for i, row in enumerate(rows, start=1):
        raw = {f: row.get(col) for f, col in chosen.items()}
        rec, reasons, warnings = clean_signal_row(raw, now)
        for w in warnings:
            warnings_count[w] += 1
        if rec is None:
            for r in reasons:
                reasons_count[r] += 1
            rejected.append({"row": i, "reasons": reasons, "values": {k: text(v) for k, v in raw.items()}})
            continue
        if rec["company_ref"] and rec["company_ref"] not in known:
            warnings_count["company_ref not in the company submission (kept, not linked)"] += 1
        rec["_source"] = "signals_team_" + team
        rec["_submission"] = source
        rec["_company_submission"] = company_source
        rec["_file"] = os.path.basename(path)
        rec["_ingested_at"] = now
        accepted[rec["source_record_id"]] = rec
    good = list(accepted.values())
    report = {"team": team, "source": source, "kind": "signals", "companies": company_source,
              "file": os.path.basename(path), "ingested_at": now, "dry_run": dry_run,
              "rows_in_file": len(rows), "accepted": len(good), "rejected": len(rejected),
              "column_mapping": chosen, "dropped_columns": dropped,
              "linked_to_company_rows": sum(1 for r in good if r["company_ref"] in known),
              "reject_reasons": dict(reasons_count.most_common()), "warnings": dict(warnings_count.most_common()),
              "signal_types": dict(Counter(r["signal_type"] for r in good).most_common()),
              "rejected_examples": rejected[:5]}
    if not dry_run and good:
        out_dir = os.path.join(config.RAW_DIR, "signals_team_" + team)
        os.makedirs(out_dir, exist_ok=True)
        tmp = os.path.join(out_dir, source + ".jsonl.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            for r in good:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        os.replace(tmp, os.path.join(out_dir, source + ".jsonl"))
        os.makedirs(config.REPORT_DIR, exist_ok=True)
        with open(os.path.join(config.REPORT_DIR, "rejected_signals_team_" + team + "_" + source + ".jsonl"), "w", encoding="utf-8") as f:
            for r in rejected:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        keep = os.path.join(config.DATA_DIR, "submissions", team, source)
        os.makedirs(keep, exist_ok=True)
        shutil.copy2(path, os.path.join(keep, now.replace(":", "") + "_" + os.path.basename(path)))
        with open(os.path.join(config.REPORT_DIR, "ingest_signals_team_" + team + "_" + source + ".json"), "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=1)
    return report


def main(argv=None):
    p = argparse.ArgumentParser(description="Validate a team data file into the Jusoor company contract.")
    p.add_argument("--file", required=True)
    p.add_argument("--team", required=True, help="who sent it: a-z, 0-9, _ (e.g. sara)")
    p.add_argument("--source", required=True, help="what it is: a-z, 0-9, _ (e.g. cairo_clinics)")
    p.add_argument("--mapping", help="YAML column mapping (schema/mapping_example.yaml)")
    p.add_argument("--table", help="table name for a database file or .sql dump")
    p.add_argument("--dry-run", action="store_true", help="check only, store nothing")
    p.add_argument("--kind", choices=["companies", "signals"], default="companies",
                   help="signals: buying signals that point at an earlier company submission (--companies)")
    p.add_argument("--companies", help="for --kind signals: the --source name of the team's company submission")
    a = p.parse_args(argv)
    try:
        if a.kind == "signals":
            if not a.companies:
                raise ValueError("--kind signals needs --companies <company submission source name>")
            report = ingest_signals(a.file, a.team, a.source, a.companies, a.mapping, a.table, a.dry_run)
        else:
            report = ingest(a.file, a.team, a.source, a.mapping, a.table, a.dry_run)
    except (ValueError, OSError, sqlite3.Error, json.JSONDecodeError) as e:
        print(json.dumps({"error": str(e)}, ensure_ascii=False))
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=1))
    return 1 if report.get("error") or report["accepted"] == 0 else 0


if __name__ == "__main__":
    sys.exit(main())
