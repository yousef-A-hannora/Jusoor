"""
Build the Jusoor warehouse (DuckDB file: warehouse/jusoor.duckdb) from data/raw/.

Steps and schemas:
  raw        views on the raw files, exactly as collected (JSONL / Parquet)
  clean      cleaned, typed tables, one row per source record (clean.company_records, news, ...)
  (merge)    duplicates are merged: same website/name key, then same name within ~300 m
  gold / silver / bronze .companies
             the three DATA LEVELS, same columns and rules; every company is in exactly one:
               gold    contact (phone or email) + category + description
               silver  contact (phone or email) + category
               bronze  everything else that passed the rules
             a company whose data improves moves up a level and keeps its company_id
  analytics  companies (view of all three levels + data_level), dim_company, company_sources,
             fact_signal (buying signals), lead_view (score 0-100), level_changes (moves this build)
  meta       source_catalog (rows, size, licence of each source), rejected_companies

Only rows that passed the reviewer check are in data/raw (rejected rows are in
data/reports/rejected_*.jsonl), so the warehouse holds verified data only.
Crawler sources marked `gate: true` in sources.yaml (and agent-built sources with contract: company in
sources.agent.yaml) are read from data/staged/ instead:
rows get there only through harness/pipeline.py (verification + contract checks).
The level tables are created from schema/warehouse_companies.sql (constraints) and keep
stable company_id values (and each company's last level) in warehouse/company_ids.duckdb. The new file replaces the
live warehouse only when the whole build passed.

Run inside the harness image:  python warehouse/build.py
"""

import glob
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import duckdb

from harness import config
from harness import sources as source_defs
from harness import storage


def posix(path):
    return path.replace("\\", "/")


def columns_of(db, schema, table):
    return {r[0] for r in db.execute("SELECT column_name FROM information_schema.columns WHERE table_schema = ? AND table_name = ?",
                                       [schema, table]).fetchall()}


def has_files(source, pattern, base=None):
    return len(glob.glob(os.path.join(base or config.RAW_DIR, source, pattern))) > 0


def raw_glob(source, pattern, base=None):
    return posix(os.path.join(base or config.RAW_DIR, source, pattern))


def parquet_columns(db, path_glob):
    columns = []
    for row in db.execute("DESCRIBE SELECT * FROM read_parquet('" + path_glob + "')").fetchall():
        columns.append(row[0])
    return columns


def build_raw(db, sources):
    db.execute("CREATE SCHEMA IF NOT EXISTS raw")
    made = []
    for source_id in sources:
        if sources[source_id].get("gate"):
            # gated crawler source: only rows that passed harness/pipeline.py stage (data/staged) are read
            if has_files(source_id, "*.jsonl", config.STAGED_DIR):
                db.execute("CREATE OR REPLACE VIEW raw." + source_id + " AS SELECT * FROM read_json_auto('" +
                           raw_glob(source_id, "*.jsonl", config.STAGED_DIR) +
                           "', format = 'newline_delimited', union_by_name = true, sample_size = -1)")
                made.append(source_id)
            continue
        if has_files(source_id, "*.parquet"):
            db.execute("CREATE OR REPLACE VIEW raw." + source_id + " AS SELECT * FROM read_parquet('" +
                       raw_glob(source_id, "*.parquet") + "', filename = true)")
            made.append(source_id)
        elif has_files(source_id, "*.jsonl"):
            db.execute("CREATE OR REPLACE VIEW raw." + source_id + " AS SELECT * FROM read_json_auto('" +
                       raw_glob(source_id, "*.jsonl") + "', format = 'newline_delimited', union_by_name = true, sample_size = -1)")
            made.append(source_id)
    return made


# A few SQL helpers used in the clean layer
# keep latin letters, digits and the Arabic block (the real characters, RE2 has no \u escapes)
NAME_NORM = "trim(regexp_replace(lower({x}), '[^a-z0-9؀-ۿ]+', ' ', 'g'))"
DOMAIN = "company_domain({x})"

# Hosts that are NOT a company's own website (social pages, link pages, maps, delivery apps).
# Without this, thousands of unrelated places with an Instagram link merge into one "company".
NOT_COMPANY_HOSTS = [
    "instagram.com", "facebook.com", "fb.com", "fb.me", "linktr.ee", "goo.gl", "maps.app.goo.gl",
    "google.com", "sites.google.com", "g.page", "business.site", "youtube.com", "youtu.be",
    "tiktok.com", "wa.me", "whatsapp.com", "api.whatsapp.com", "t.me", "telegram.me",
    "twitter.com", "x.com", "linkedin.com", "snapchat.com", "pinterest.com", "bit.ly",
    "linkin.bio", "beacons.ai", "taplink.cc", "linkr.bio", "msha.ke", "bio.link",
    "talabat.com", "deliveroo.ae", "deliveroo.com", "hungerstation.com", "jahez.net",
    "ubereats.com", "zomato.com", "careem.com", "noon.com", "tripadvisor.com", "booking.com",
    "expedia.com", "foursquare.com", "yelp.com", "apple.com", "apps.apple.com", "play.google.com",
]


def create_macros(db):
    # company description: the company's own words about what it does. Dropped when it is only the
    # name again, too short to say anything (< 15 characters), or carries contact details (an email
    # or a phone number may belong to a person). Spaces collapsed, cut at 2000 characters.
    db.execute("""
        CREATE OR REPLACE MACRO desc_norm(d) AS trim(regexp_replace(CAST(d AS VARCHAR), '\\s+', ' ', 'g'))
    """)
    db.execute("""
        CREATE OR REPLACE MACRO clean_desc(d, n) AS
            CASE WHEN desc_norm(d) IS NULL OR length(desc_norm(d)) < 15
                      OR lower(desc_norm(d)) = lower(trim(CAST(n AS VARCHAR)))
                      OR regexp_matches(desc_norm(d), '[^@\\s]+@[^@\\s]+\\.[A-Za-z]{2,}')
                      OR regexp_matches(regexp_replace(desc_norm(d), '[\\s().-]', '', 'g'), '\\+?[0-9]{8,}')
                 THEN NULL ELSE left(desc_norm(d), 2000) END
    """)
    quoted = []
    for host in NOT_COMPANY_HOSTS:
        quoted.append("'" + host + "'")
    hosts = "[" + ", ".join(quoted) + "]"
    db.execute("""
        CREATE OR REPLACE MACRO clean_host(u) AS
            nullif(regexp_replace(regexp_replace(regexp_replace(lower(trim(u)), '^[''"`.,;\\s]+', ''),
                                                 '^(https?://)?(www\\.|m\\.)?', ''), '[/?#:\\s''"`,;].*$', ''), '')
    """)
    db.execute("""
        CREATE OR REPLACE MACRO company_domain(u) AS
            CASE WHEN clean_host(u) IS NULL THEN NULL
                 -- a real host name: labels of letters/digits/hyphens, not starting or ending with a hyphen
                 WHEN NOT regexp_full_match(clean_host(u), '[a-z0-9]([a-z0-9-]*[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*\\.[a-z]{2,}') THEN NULL
                 WHEN list_contains(""" + hosts + """, clean_host(u)) THEN NULL
                 WHEN list_bool_or(list_transform(""" + hosts + """, h -> ends_with(clean_host(u), '.' || h))) THEN NULL
                 ELSE clean_host(u) END
    """)
    # phone to E.164 (+<country code><number>) for the company tables; NULL when it cannot be made valid.
    # country code and allowed national lengths match PHONE_RULES in harness/ingest.py
    db.execute("CREATE OR REPLACE MACRO phone_digits(p) AS regexp_replace(regexp_replace(coalesce(p, ''), '[^0-9]', '', 'g'), '^00', '')")
    db.execute("""CREATE OR REPLACE MACRO phone_code(cc) AS CASE cc WHEN 'EG' THEN '20' WHEN 'SA' THEN '966' WHEN 'AE' THEN '971'
        WHEN 'KW' THEN '965' WHEN 'BH' THEN '973' WHEN 'QA' THEN '974' WHEN 'OM' THEN '968' WHEN 'JO' THEN '962' END""")
    db.execute("""CREATE OR REPLACE MACRO phone_lens(cc) AS CASE cc WHEN 'EG' THEN [8, 9, 10] WHEN 'SA' THEN [8, 9]
        WHEN 'AE' THEN [8, 9] WHEN 'JO' THEN [8, 9] ELSE [8] END""")
    db.execute("""
        CREATE OR REPLACE MACRO e164(p, cc) AS CASE
            WHEN phone_digits(p) = '' THEN NULL
            WHEN (ltrim(p) LIKE '+%' OR regexp_replace(p, '[^0-9]', '', 'g') LIKE '00%')
                 AND length(phone_digits(p)) BETWEEN 8 AND 15 THEN '+' || phone_digits(p)
            WHEN phone_code(cc) IS NULL THEN NULL
            WHEN starts_with(phone_digits(p), phone_code(cc))
                 AND list_contains(phone_lens(cc), length(phone_digits(p)) - length(phone_code(cc))) THEN '+' || phone_digits(p)
            WHEN starts_with(phone_digits(p), '0') AND list_contains(phone_lens(cc), length(phone_digits(p)) - 1)
                 THEN '+' || phone_code(cc) || substr(phone_digits(p), 2)
            WHEN list_contains(phone_lens(cc), length(phone_digits(p))) THEN '+' || phone_code(cc) || phone_digits(p)
            ELSE NULL END
    """)


PHONE = "nullif(regexp_replace({x}, '[^0-9+]', '', 'g'), '')"


# Foursquare: businesses only. Drop places Foursquare itself flags as closed / not existing /
# duplicate / private / inappropriate / to delete, and categories that are not businesses
# (roads, homes, government, mosques, schools, parks, farms, uncategorized).
FSQ_KEEP_TOP = ["Dining and Drinking", "Business and Professional Services", "Retail", "Health and Medicine",
                "Arts and Entertainment", "Sports and Recreation"]
FSQ_KEEP_SUB = ["Travel and Transportation > Lodging", "Travel and Transportation > Fuel Station",
                "Travel and Transportation > Travel Agency", "Travel and Transportation > Transportation Service",
                "Event > Marketplace"]
FSQ_BUSINESS_FILTER = (
    "AND NOT list_has_any(coalesce(unresolved_flags, []), ['closed', 'doesnt_exist', 'duplicate', 'privatevenue', 'inappropriate', 'delete']) "
    "AND (list_contains(['" + "', '".join(FSQ_KEEP_TOP) + "'], split_part(fsq_category_labels[1], ' > ', 1)) "
    "OR list_bool_or(list_transform(['" + "', '".join(FSQ_KEEP_SUB) + "'], k -> starts_with(fsq_category_labels[1], k))))"
)


FREEMAIL = str([
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.uk", "yahoo.fr", "ymail.com", "rocketmail.com",
    "hotmail.com", "hotmail.co.uk", "hotmail.fr", "outlook.com", "outlook.sa", "live.com", "msn.com",
    "icloud.com", "me.com", "mac.com", "aol.com", "mail.com", "gmx.com", "yandex.com", "yandex.ru",
    "protonmail.com", "proton.me", "zoho.com", "mail.ru", "qq.com", "163.com", "inbox.com",
    # consumer ISP mailboxes and common typos seen in the data
    "emirates.net.ae", "eim.ae", "link.net", "tedata.net.eg", "windowslive.com", "facebook.com", "gmai.com",
    "gmail.con", "gmail.co", "hotmail.con", "yahoo.con", "live.co.uk",
])


# Yello: country, (lat_min, lat_max, lon_min, lon_max), phone country code, local number shape
YELLO_COUNTRIES = [
    ("AE", (22.5, 26.5, 51.0, 56.6), "971", "0[2-9][0-9]{7,8}|[2-9][0-9]{7,8}"),
    ("EG", (21.9, 31.8, 24.6, 37.0), "20", "0[1-9][0-9]{7,9}|1[0125][0-9]{8}"),
    ("KW", (28.5, 30.2, 46.5, 48.6), "965", "[124569][0-9]{7}"),
]


def fill(template, value):
    return template.replace("{x}", value)


def contract_part(db, source_id, record_id_sql):
    """A source already in the company contract (team files, agent-built crawlers): every value cast, because a
    column that is empty in all rows of a file is typed NULL/JSON by read_json_auto."""
    return ("SELECT '" + source_id + "' AS source, " + record_id_sql + " AS source_record_id, " +
            "CAST(company_name AS VARCHAR) AS name, CAST(normalized_name AS VARCHAR) AS name_norm, " +
            "CAST(industry AS VARCHAR) AS category, CAST(country AS VARCHAR) AS country, CAST(city AS VARCHAR) AS city, " +
            "CAST(address AS VARCHAR) AS address, try_cast(lon AS DOUBLE) AS lon, try_cast(lat AS DOUBLE) AS lat, " +
            fill(DOMAIN, "CAST(domain AS VARCHAR)") + " AS website_domain, CAST(phone AS VARCHAR) AS phone, " +
            "CAST(email AS VARCHAR) AS email, CAST(industry AS VARCHAR) AS industry, " +
            "CAST(cr_or_700_number AS VARCHAR) AS cr_or_700_number, CAST(trade_license_no AS VARCHAR) AS trade_license_no, " +
            "CAST(website AS VARCHAR) AS website, CAST(company_stage AS VARCHAR) AS company_stage, " +
            "CAST(head_count AS VARCHAR) AS head_count, CAST(description AS VARCHAR) AS description, " +
            ("CAST(source_url AS VARCHAR)" if "source_url" in columns_of(db, "raw", source_id) else "NULL::VARCHAR") +
            " AS source_url, try_cast(collected_at AS TIMESTAMP) AS collected_at FROM raw." + source_id +
            " WHERE company_name IS NOT NULL")


def build_clean(db, raw_views, sources=None):
    db.execute("CREATE SCHEMA IF NOT EXISTS clean")
    sources = sources or {}
    parts = []

    if "overture_places" in raw_views:
        columns = parquet_columns(db, raw_glob("overture_places", "*.parquet"))
        category = "NULL"
        options = []
        for name in ["category", "basic_category", "category_legacy"]:
            if name in columns:
                options.append(name)
        if options:
            category = "coalesce(" + ", ".join(options) + ")"
        parts.append(
            "SELECT 'overture_places' AS source, id AS source_record_id, name, " +
            fill(NAME_NORM, "name") + " AS name_norm, " + category + " AS category, country, " +
            "locality AS city, address, lon, lat, " +
            fill(DOMAIN, "websites[1]") + " AS website_domain, " +
            fill(PHONE, "phones[1]") + " AS phone, emails[1] AS email, " +
            "confidence, NULL::TIMESTAMP AS collected_at FROM raw.overture_places WHERE name IS NOT NULL"
        )
    if "osm_businesses" in raw_views:
        parts.append(
            "SELECT 'osm_businesses' AS source, osm_type || '/' || osm_id AS source_record_id, name, " +
            fill(NAME_NORM, "name") + " AS name_norm, kind AS category, country, city, lon, lat, " +
            fill(DOMAIN, "website") + " AS website_domain, " + fill(PHONE, "phone") + " AS phone, email, " +
            "clean_desc(coalesce(tags['description'], tags['description:en'], tags['description:ar']), name) AS description, " +
            "'https://www.openstreetmap.org/' || osm_type || '/' || osm_id AS source_url, " +
            "CAST(_collected_at AS TIMESTAMP) AS collected_at FROM raw.osm_businesses WHERE name IS NOT NULL"
        )
    if "foursquare_os_places" in raw_views:
        parts.append(
            "SELECT 'foursquare_os_places' AS source, fsq_place_id AS source_record_id, name, " +
            fill(NAME_NORM, "name") + " AS name_norm, fsq_category_labels[1] AS category, country, locality AS city, " +
            "address, longitude AS lon, latitude AS lat, " + fill(DOMAIN, "website") + " AS website_domain, " +
            fill(PHONE, "tel") + " AS phone, email, try_cast(date_refreshed AS DATE) AS last_refreshed " +
            "FROM raw.foursquare_os_places WHERE name IS NOT NULL AND date_closed IS NULL " + FSQ_BUSINESS_FILTER
        )
    if "google_places" in raw_views:
        parts.append(
            "SELECT 'google_places' AS source, place_id AS source_record_id, name, " + fill(NAME_NORM, "name") +
            " AS name_norm, primary_type AS category, country, city_searched AS city, address, lon, lat, " +
            fill(DOMAIN, "website") + " AS website_domain, " + fill(PHONE, "phone") + " AS phone, " +
            "CAST(_collected_at AS TIMESTAMP) AS collected_at FROM raw.google_places WHERE business_status IS DISTINCT FROM 'CLOSED_PERMANENTLY'"
        )
    # Yello business directories (yello.ae, egyptyello.com, kuwaityello.com). The directory has spam
    # listings (foreign companies with the country name added to the address), so:
    #   - a listing whose map position is a real point OUTSIDE its country is dropped
    #   - a map position that is not a real point (e.g. 1000, 14002) becomes NULL
    #   - a phone is kept only if it has the country code or a local number shape for that country
    for country, box, code, local in YELLO_COUNTRIES:
        source_id = "yello_" + country.lower()
        if source_id not in raw_views:
            continue
        lat_ok = "(try_cast(lat AS DOUBLE) BETWEEN -90 AND 90 AND try_cast(lon AS DOUBLE) BETWEEN -180 AND 180)"
        in_box = ("(try_cast(lat AS DOUBLE) BETWEEN " + str(box[0]) + " AND " + str(box[1]) +
                  " AND try_cast(lon AS DOUBLE) BETWEEN " + str(box[2]) + " AND " + str(box[3]) + ")")
        digits = "regexp_replace(phone, '[^0-9]', '', 'g')"
        phone_ok = ("CASE WHEN regexp_full_match(" + digits + ", '(00)?" + code + "[0-9]{7,10}') "
                    "OR regexp_full_match(" + digits + ", '" + local + "') THEN " + fill(PHONE, "phone") + " END")
        parts.append(
            "SELECT '" + source_id + "' AS source, CAST(company_id AS VARCHAR) AS source_record_id, company_name AS name, " +
            fill(NAME_NORM, "company_name") + " AS name_norm, NULL::VARCHAR AS category, '" + country + "' AS country, " +
            "replace(city_slug, '_', ' ') AS city, address, " +
            "CASE WHEN " + in_box + " THEN try_cast(lon AS DOUBLE) END AS lon, " +
            "CASE WHEN " + in_box + " THEN try_cast(lat AS DOUBLE) END AS lat, " +
            phone_ok + " AS phone, nullif(CAST(founded AS VARCHAR), '') AS founded, " +
            (("clean_desc(tagline, company_name)" if "tagline" in columns_of(db, "raw", source_id) else "NULL::VARCHAR") +
             " AS description, ") +
            # the company's own page in the directory
            ("CAST(link AS VARCHAR)" if "link" in columns_of(db, "raw", source_id) else "NULL::VARCHAR") + " AS source_url, " +
            "CAST(_collected_at AS TIMESTAMP) AS collected_at FROM raw." + source_id +
            # coalesce: a listing with no map position gives NULL here and must be kept, not dropped
            " WHERE company_name IS NOT NULL AND NOT coalesce(" + lat_ok + " AND NOT " + in_box + ", false)"
        )
    # Team submissions (harness/ingest.py): already cleaned to the contract in schema/company_record.schema.json
    for source_id in sorted(raw_views):
        if source_id.startswith("team_"):
            parts.append(contract_part(db, source_id, "CAST(_submission AS VARCHAR) || ':' || CAST(source_record_id AS VARCHAR)"))
    # Agent-built crawlers (contract: company in sources.agent.yaml): forced into the contract by harness/pipeline.py
    for source_id in sorted(raw_views):
        if (sources.get(source_id) or {}).get("contract") == "company" and not source_id.startswith("team_"):
            parts.append(contract_part(db, source_id, "CAST(source_record_id AS VARCHAR)"))
    # Company registries: no location, but legal facts
    if "gleif_lei" in raw_views:
        parts.append(
            "SELECT 'gleif_lei' AS source, lei AS source_record_id, legal_name AS name, " + fill(NAME_NORM, "legal_name") +
            " AS name_norm, country, coalesce(hq_city, legal_city) AS city, legal_address AS address, " +
            "legal_name, lei, registered_as AS registration_number, entity_status AS legal_status, " +
            "'https://search.gleif.org/#/record/' || lei AS source_url, " +
            "CAST(_collected_at AS TIMESTAMP) AS collected_at FROM raw.gleif_lei"
        )
    if "wikidata_companies" in raw_views:
        parts.append(
            "SELECT 'wikidata_companies' AS source, wikidata_id AS source_record_id, coalesce(name_en, name_ar) AS name, " +
            fill(NAME_NORM, "coalesce(name_en, name_ar)") + " AS name_norm, array_to_string(industries, ', ') AS category, " +
            "country, headquarters AS city, " + fill(DOMAIN, "official_website") + " AS website_domain, " +
            "array_to_string(industries, ', ') AS industry, employees, founded, isin, " +
            "'https://www.wikidata.org/wiki/' || wikidata_id AS source_url, " +
            "CAST(_collected_at AS TIMESTAMP) AS collected_at FROM raw.wikidata_companies WHERE coalesce(name_en, name_ar) IS NOT NULL"
        )
    if parts:
        db.execute("CREATE OR REPLACE TABLE clean.company_records AS " + " UNION ALL BY NAME ".join(parts))
        # same record id twice (e.g. two runs) -> keep one
        db.execute("""
            CREATE OR REPLACE TABLE clean.company_records AS
            SELECT * FROM clean.company_records
            QUALIFY row_number() OVER (PARTITION BY source, source_record_id ORDER BY collected_at DESC NULLS LAST) = 1
        """)
        # columns some sources bring; make sure they exist even if that source is missing
        extra = {"address": "VARCHAR", "lon": "DOUBLE", "lat": "DOUBLE", "phone": "VARCHAR", "email": "VARCHAR",
                 "website_domain": "VARCHAR", "category": "VARCHAR", "confidence": "DOUBLE", "collected_at": "TIMESTAMP",
                 "legal_name": "VARCHAR", "lei": "VARCHAR", "registration_number": "VARCHAR", "legal_status": "VARCHAR",
                 "industry": "VARCHAR", "employees": "DOUBLE", "founded": "VARCHAR", "isin": "VARCHAR", "last_refreshed": "DATE",
                 # team submission contract fields
                 "cr_or_700_number": "VARCHAR", "trade_license_no": "VARCHAR", "website": "VARCHAR",
                 "company_stage": "VARCHAR", "head_count": "VARCHAR", "description": "VARCHAR",
                 # the page the record was read from (NULL when the source has no page, e.g. Overture, Foursquare)
                 "source_url": "VARCHAR"}
        for name in extra:
            db.execute("ALTER TABLE clean.company_records ADD COLUMN IF NOT EXISTS " + name + " " + extra[name])
        # Company data only: an address on a free webmail service (gmail, yahoo...) can be a person's
        # own mailbox, so we do not keep it. Only emails on a company's own domain stay.
        db.execute("""
            UPDATE clean.company_records SET email = NULL
            WHERE email IS NOT NULL AND (
                list_contains(""" + FREEMAIL + """, split_part(lower(trim(email)), '@', 2))
                OR regexp_matches(split_part(lower(trim(email)), '@', 2), '^(g?m?a?i?l|gamil|gmil|gmal|gmial|hotmial|hotmal|yaho|yahooo)\\.')
                -- university mailboxes on clinic listings are a doctor's own address
                OR regexp_matches(split_part(lower(trim(email)), '@', 2), '(^|\\.)(edu|ac)(\\.[a-z]{2})?$')
                OR NOT regexp_matches(lower(trim(email)), '^[^@\\s]+@[a-z0-9.-]+\\.[a-z]{2,}$'))
        """)

    news = []
    for source_id in ["wamda_news", "zawya_news"]:
        if source_id in raw_views:
            columns = []
            for row in db.execute("DESCRIBE raw." + source_id).fetchall():
                columns.append(row[0])
            teaser = "CAST(teaser AS VARCHAR)" if "teaser" in columns else "NULL::VARCHAR"
            published = "CAST(published AS VARCHAR)" if "published" in columns else ("CAST(date AS VARCHAR)" if "date" in columns else "NULL::VARCHAR")
            category = "CAST(category AS VARCHAR)" if "category" in columns else "NULL::VARCHAR"
            news.append("SELECT '" + source_id + "' AS source, headline, link, " + teaser + " AS teaser, " + published +
                        " AS published_text, " + category + " AS category, " +
                        "CAST(_collected_at AS TIMESTAMP) AS collected_at, _snapshot FROM raw." + source_id)
    if news:
        db.execute("CREATE OR REPLACE TABLE clean.news AS SELECT * FROM (" + " UNION ALL ".join(news) + ") " +
                   "QUALIFY row_number() OVER (PARTITION BY link ORDER BY collected_at) = 1")

    if "gulfood_exhibitors" in raw_views:
        data_columns = []
        for row in db.execute("DESCRIBE raw.gulfood_exhibitors").fetchall():
            if not row[0].startswith("_"):
                data_columns.append('"' + row[0] + '"')
        db.execute("CREATE OR REPLACE TABLE clean.exhibitors AS SELECT " + ", ".join(data_columns) +
                   ", 'gulfood_exhibitors' AS source, _url AS evidence_url, " +
                   "min(CAST(_collected_at AS TIMESTAMP)) AS collected_at FROM raw.gulfood_exhibitors " +
                   "GROUP BY ALL")

    jobs = []
    for source_id in ["wuzzuf_jobs", "gulftalent_jobs"]:
        if source_id in raw_views:
            jobs.append("SELECT '" + source_id + "' AS source, * EXCLUDE (_source) FROM raw." + source_id)
    if jobs:
        db.execute("CREATE OR REPLACE TABLE clean.job_posts AS " + " UNION ALL BY NAME ".join(jobs))

    if "company_websites" in raw_views:
        db.execute("""CREATE OR REPLACE TABLE clean.website_pages AS
            SELECT domain, page, title, length(text) AS text_chars,
                   -- keep only emails on the site's own domain (drops gmail/example.com placeholders and
                   -- addresses that come from a web designer's footer)
                   list_filter(company_emails, e -> split_part(lower(e), '@', 2) = domain
                                               OR ends_with(split_part(lower(e), '@', 2), '.' || domain)
                                               OR split_part(split_part(lower(e), '@', 2), '.', 1) = split_part(domain, '.', 1)) AS company_emails,
                   text, CAST(_collected_at AS TIMESTAMP) AS collected_at, _url AS url
            FROM raw.company_websites
            -- soft 404: the site answered 200 but the page says it does not exist
            WHERE NOT regexp_matches(lower(coalesce(title, '')), 'page not found|404|not found|الصفحة غير موجودة')""")

    listed = []
    exchanges = {"listed_dfm": ("DFM", "AE"), "listed_adx": ("ADX", "AE"), "listed_egx": ("EGX", "EG"),
                 "listed_tadawul": ("Tadawul", "SA"), "listed_boursa_kuwait": ("Boursa Kuwait", "KW")}
    for source_id in exchanges:
        if source_id in raw_views:
            exchange, country = exchanges[source_id]
            listed.append("SELECT '" + source_id + "' AS source, '" + exchange + "' AS exchange, '" + country +
                          "' AS country, company_name, symbol, sector, coalesce(profile_link, _url) AS evidence_url, " +
                          "CAST(_collected_at AS TIMESTAMP) AS collected_at FROM raw." + source_id)
    if listed:
        db.execute("CREATE OR REPLACE TABLE clean.listed_companies AS " + " UNION ALL ".join(listed))


def table_exists(db, schema, name):
    query = "SELECT count(*) FROM information_schema.tables WHERE table_schema = ? AND table_name = ?"
    return db.execute(query, [schema, name]).fetchone()[0] > 0


SIGNAL_RULES = [
    ("funding", "raise|raises|raised|funding|seed|series a|series b|series c|invest|round|تمويل|جولة"),
    ("expansion", "expand|expands|expansion|opens|launch|launches|new branch|new factory|plant|facility|enters|فرع|مصنع|توسع|افتتاح"),
    ("partnership", "partner|partners|partnership|agreement|mou|deal|signs|شراكة|اتفاقية"),
    ("acquisition", "acquire|acquires|acquisition|merger|استحواذ"),
]
COUNTRY_RULES = [
    ("EG", "egypt|egyptian|cairo|alexandria|مصر|القاهرة"),
    ("SA", "saudi|ksa|riyadh|jeddah|dammam|السعودية|الرياض|جدة"),
    ("AE", "uae|emirates|dubai|abu dhabi|sharjah|الإمارات|دبي|أبوظبي"),
    ("KW", "kuwait|الكويت"),
]


def case_from_rules(rules, column):
    sql = "CASE"
    for label, pattern in rules:
        sql = sql + " WHEN regexp_matches(lower(" + column + "), '" + pattern + "') THEN '" + label + "'"
    return sql + " ELSE NULL END"


# Rules of schema/warehouse_companies.sql as reasons, checked before the insert (same order as the table).
COMPANY_RULES = [
    ("company_name missing or too short/long", "company_name IS NULL OR length(trim(company_name)) < 2 OR length(company_name) > 300"),
    ("normalized_name empty", "normalized_name IS NULL OR length(normalized_name) = 0"),
    ("country not in scope", "country IS NULL OR country NOT IN ('EG', 'SA', 'AE', 'KW', 'BH', 'QA', 'OM', 'JO', 'MENA')"),
    ("cr_or_700_number not 10 digits or not Saudi", "cr_or_700_number IS NOT NULL AND NOT (country = 'SA' AND regexp_full_match(cr_or_700_number, '[0-9]{10}'))"),
    ("domain not a host name", "domain IS NOT NULL AND NOT regexp_full_match(domain, '[a-z0-9]([a-z0-9-]*[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*\\.[a-z]{2,}')"),
    ("website not http(s)", "website IS NOT NULL AND NOT regexp_full_match(website, 'https?://\\S+')"),
    ("email not valid", "email IS NOT NULL AND NOT regexp_full_match(lower(email), '[^@\\s]+@[a-z0-9.-]+\\.[a-z]{2,}')"),
    ("phone not E.164", "phone IS NOT NULL AND NOT regexp_full_match(phone, '\\+[0-9]{8,15}')"),
    ("company_stage not allowed", "company_stage IS NOT NULL AND company_stage NOT IN ('pre_seed', 'seed', 'series_a', 'series_b', 'series_c_plus', 'growth', 'public', 'sme', 'enterprise', 'government', 'non_profit')"),
    ("head_count not a band", "head_count IS NOT NULL AND head_count NOT IN ('1-10', '11-50', '51-200', '201-500', '501-1000', '1001-5000', '5001+')"),
    ("description too short or too long", "description IS NOT NULL AND (length(description) < 15 OR length(description) > 2000)"),
    ("lat/lon out of range", "(lat IS NOT NULL AND lat NOT BETWEEN -90 AND 90) OR (lon IS NOT NULL AND lon NOT BETWEEN -180 AND 180)"),
    ("outreach_readiness not allowed", "outreach_readiness IS NULL OR outreach_readiness NOT IN ('high', 'medium', 'seed')"),
    ("source_count below 1", "source_count IS NULL OR source_count < 1"),
]
# Data levels: every clean company is stored in exactly one of gold.companies, silver.companies and
# bronze.companies. The three tables have the same columns and rules (schema/warehouse_companies.sql).
# The level is decided by data quality, description and category, checked from the top down:
LEVELS = ["gold", "silver", "bronze"]
LEVEL_RULES = [
    ("gold", "(phone IS NOT NULL OR email IS NOT NULL) AND industry IS NOT NULL AND description IS NOT NULL"),
    ("silver", "(phone IS NOT NULL OR email IS NOT NULL) AND industry IS NOT NULL"),
]
LEVEL_SQL = "CASE " + " ".join("WHEN " + cond + " THEN '" + name + "'" for name, cond in LEVEL_RULES) + " ELSE 'bronze' END"
LEVEL_RANK = "CASE {0} WHEN 'gold' THEN 3 WHEN 'silver' THEN 2 ELSE 1 END"
SCHEMA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "schema")


def load_companies(db):
    """Validate company_candidates, give each a stable id and a data level, insert each into its level's
    constrained table (gold, silver or bronze .companies)."""
    reason = "concat_ws('; ', " + ", ".join("CASE WHEN " + cond + " THEN '" + name + "' END" for name, cond in COMPANY_RULES) + ")"
    db.execute("CREATE SCHEMA IF NOT EXISTS meta")
    db.execute("CREATE OR REPLACE TEMP TABLE company_checked AS SELECT *, nullif(" + reason + ", '') AS _reject FROM company_candidates")
    db.execute("""CREATE OR REPLACE TABLE meta.rejected_companies AS
                  SELECT company_key, company_name, country, city, _reject AS reason FROM company_checked WHERE _reject IS NOT NULL""")
    # stable ids, kept in a file the rebuild never deletes (warehouse/company_ids.duckdb): every key a company
    # has ever had (its own key and its records' keys before merging) points at its id, and ids are never reused.
    # A company takes the id of its own key if known, else the smallest id of its records' keys, else a new one.
    registry = posix(os.path.join(os.path.dirname(os.path.abspath(config.WAREHOUSE_PATH)), "company_ids.duckdb"))
    db.execute("ATTACH '" + registry + "' AS reg")
    db.execute("""CREATE TABLE IF NOT EXISTS reg.company_ids (
                    company_key VARCHAR PRIMARY KEY, company_id INTEGER NOT NULL, first_seen_at TIMESTAMP NOT NULL)""")
    if db.execute("""SELECT count(*) FROM duckdb_constraints() WHERE database_name = 'reg' AND table_name = 'company_ids'
                     AND constraint_type = 'UNIQUE'""").fetchone()[0]:
        # first registry version had one key per id; several keys may now share an id
        db.execute("CREATE TABLE reg.company_ids_v2 (company_key VARCHAR PRIMARY KEY, company_id INTEGER NOT NULL, first_seen_at TIMESTAMP NOT NULL)")
        db.execute("INSERT INTO reg.company_ids_v2 SELECT * FROM reg.company_ids")
        db.execute("DROP TABLE reg.company_ids")
        db.execute("ALTER TABLE reg.company_ids_v2 RENAME TO company_ids")
    # is_primary: the key that owns the id (the company's own key); the others are keys of its records
    if not db.execute("""SELECT count(*) FROM duckdb_columns() WHERE database_name = 'reg' AND table_name = 'company_ids'
                         AND column_name = 'is_primary'""").fetchone()[0]:
        db.execute("ALTER TABLE reg.company_ids ADD COLUMN is_primary BOOLEAN DEFAULT false")
        db.execute("UPDATE reg.company_ids SET is_primary = false")
        if os.path.exists(config.WAREHOUSE_PATH):   # one-time backfill from the live warehouse
            db.execute("ATTACH '" + posix(config.WAREHOUSE_PATH) + "' AS live (READ_ONLY)")
            db.execute("""UPDATE reg.company_ids r SET is_primary = true FROM live.gold.companies g
                          WHERE g.company_key = r.company_key AND g.company_id = r.company_id""")
            db.execute("DETACH live")
    db.execute("""CREATE OR REPLACE TEMP TABLE id_members AS
                  SELECT DISTINCT company_key AS final_key, base_key AS member_key FROM clean.company_records
                  WHERE name_norm <> '' AND base_key IS NOT NULL""")
    db.execute("""CREATE OR REPLACE TEMP TABLE id_claims AS
                  SELECT c.company_key,
                         coalesce(own.company_id, (SELECT min(r.company_id) FROM id_members m JOIN reg.company_ids r
                                                   ON r.company_key = m.member_key WHERE m.final_key = c.company_key)) AS old_id,
                         CASE WHEN own.is_primary THEN 2 WHEN own.company_id IS NOT NULL THEN 1 ELSE 0 END AS owns_it
                  FROM company_checked c LEFT JOIN reg.company_ids own ON own.company_key = c.company_key
                  WHERE c._reject IS NULL""")
    # an old id claimed by two companies (a group that split): the id's owner keeps it, then a key that points at it
    db.execute("""CREATE OR REPLACE TEMP TABLE id_kept AS
                  SELECT company_key, CASE WHEN old_id IS NOT NULL AND row_number() OVER (
                                          PARTITION BY old_id ORDER BY owns_it DESC, company_key) = 1 THEN old_id END AS company_id
                  FROM id_claims""")
    top = db.execute("SELECT coalesce(max(company_id), 0) FROM reg.company_ids").fetchone()[0]
    db.execute("""CREATE OR REPLACE TEMP TABLE id_final AS
                  SELECT company_key, coalesce(company_id, CAST(""" + str(int(top)) + """ + row_number() OVER (
                         PARTITION BY company_id IS NULL ORDER BY company_key) AS INTEGER)) AS company_id
                  FROM id_kept""")
    db.execute("""INSERT INTO reg.company_ids (company_key, company_id, first_seen_at, is_primary)
                  SELECT company_key, company_id, now()::TIMESTAMP, true FROM id_final f
                  WHERE NOT EXISTS (SELECT 1 FROM reg.company_ids r WHERE r.company_key = f.company_key)""")
    # a company that now owns an id it reached through a record key becomes that id's owner;
    # a key that left the group it was merged into keeps the new id it was given here
    db.execute("""UPDATE reg.company_ids r SET company_id = f.company_id, is_primary = true FROM id_final f
                  WHERE r.company_key = f.company_key AND (r.company_id <> f.company_id OR NOT r.is_primary)""")
    db.execute("""INSERT INTO reg.company_ids (company_key, company_id, first_seen_at, is_primary)
                  SELECT m.member_key, any_value(f.company_id), now()::TIMESTAMP, false FROM id_members m JOIN id_final f ON f.company_key = m.final_key
                  WHERE NOT EXISTS (SELECT 1 FROM reg.company_ids r WHERE r.company_key = m.member_key)
                  GROUP BY m.member_key""")
    # each clean company goes to exactly ONE level table: gold, silver or bronze (see LEVEL_RULES)
    db.execute("CREATE OR REPLACE TEMP TABLE company_leveled AS SELECT c.*, r.company_id AS _id, " + LEVEL_SQL +
               " AS _level FROM company_checked c JOIN id_final r USING (company_key) WHERE c._reject IS NULL")
    # level history, kept in the id registry: a company whose data improved since the last build moves up a level
    # (same company_id); analytics.level_changes lists the moves of this build
    db.execute("""CREATE TABLE IF NOT EXISTS reg.company_levels (
                    company_id INTEGER PRIMARY KEY, data_level VARCHAR NOT NULL, level_since TIMESTAMP NOT NULL)""")
    db.execute("""CREATE OR REPLACE TABLE analytics.level_changes AS
                  SELECT c._id AS company_id, c.company_key, c.company_name, h.data_level AS from_level, c._level AS to_level,
                         CASE WHEN """ + LEVEL_RANK.format("c._level") + " > " + LEVEL_RANK.format("h.data_level") +
               """ THEN 'up' ELSE 'down' END AS direction, now()::TIMESTAMP AS changed_at
                  FROM company_leveled c JOIN reg.company_levels h ON h.company_id = c._id
                  WHERE h.data_level <> c._level""")
    db.execute("""UPDATE reg.company_levels h SET data_level = c._level, level_since = now()::TIMESTAMP
                  FROM company_leveled c WHERE h.company_id = c._id AND h.data_level <> c._level""")
    db.execute("""INSERT INTO reg.company_levels SELECT c._id, c._level, now()::TIMESTAMP FROM company_leveled c
                  WHERE NOT EXISTS (SELECT 1 FROM reg.company_levels h WHERE h.company_id = c._id)""")
    with open(os.path.join(SCHEMA_DIR, "warehouse_companies.sql"), encoding="utf-8") as f:
        ddl = f.read()
    for level in LEVELS:
        db.execute("CREATE SCHEMA IF NOT EXISTS " + level)
        db.execute("DROP TABLE IF EXISTS " + level + ".companies")
        db.execute(ddl.replace("{level}", level))
    columns = [r[0] for r in db.execute("DESCRIBE gold.companies").fetchall()]
    select = ", ".join("_id" if c == "company_id" else c for c in columns)
    for level in LEVELS:
        db.execute("INSERT INTO " + level + ".companies (" + ", ".join(columns) + ") SELECT " + select +
                   " FROM company_leveled WHERE _level = '" + level + "' ORDER BY _id")
    # all companies in one place, with the level each one is in
    db.execute("CREATE OR REPLACE VIEW analytics.companies AS " + " UNION ALL ".join(
        "SELECT '" + level + "' AS data_level, * FROM " + level + ".companies" for level in LEVELS))
    db.execute("DETACH reg")


def build_companies(db):
    db.execute("CREATE SCHEMA IF NOT EXISTS analytics")

    if table_exists(db, "clean", "company_records"):
        # company_key: the website domain when known (strongest id), else name + country + city.
        # Stored on every source record, so all company tables and the signal links use the same key.
        db.execute("ALTER TABLE clean.company_records ADD COLUMN IF NOT EXISTS company_key VARCHAR")
        db.execute("""
            UPDATE clean.company_records SET company_key =
                coalesce('d:' || website_domain || '|' || coalesce(country, ''),
                         'n:' || md5(name_norm || '|' || coalesce(country, '') || '|' || coalesce(lower(city), '')))
        """)
        # Merge the same company listed by several sources: same name (letters and digits only), same country,
        # map positions in the same ~300 m grid cell (0.003 degrees). The city text is not used, because
        # sources write it differently (دبي / Dubai). The smallest key wins, so a website key ('d:') beats a name key.
        db.execute("""
            CREATE OR REPLACE TEMP TABLE key_merge AS
            WITH names AS (
                -- each key's most common name, ties broken by the name itself, so every build groups the same way
                SELECT company_key, nn FROM (
                    SELECT company_key, lower(regexp_replace(name, '[^\\p{L}\\p{N}]', '', 'g')) AS nn, count(*) AS n
                    FROM clean.company_records WHERE name_norm <> '' GROUP BY 1, 2)
                QUALIFY row_number() OVER (PARTITION BY company_key ORDER BY n DESC, nn) = 1
            ),
            k AS (
                SELECT company_key, min(country) AS country, avg(lat) AS lat, avg(lon) AS lon
                FROM clean.company_records WHERE name_norm <> '' GROUP BY company_key
            )
            SELECT company_key,
                   min(company_key) OVER (PARTITION BY country, nn, round(lat / 0.003), round(lon / 0.003)) AS merged_key
            FROM k JOIN names USING (company_key) WHERE length(nn) >= 4 AND lat IS NOT NULL AND lon IS NOT NULL
        """)
        # base_key keeps each record's own key from before the merge: the id registry uses it, so a company
        # keeps its company_id when a new record joins its group and changes the group's key
        db.execute("ALTER TABLE clean.company_records ADD COLUMN IF NOT EXISTS base_key VARCHAR")
        db.execute("UPDATE clean.company_records SET base_key = company_key")
        db.execute("""
            UPDATE clean.company_records r SET company_key = m.merged_key
            FROM key_merge m WHERE r.company_key = m.company_key AND m.merged_key <> m.company_key
        """)
        db.execute("""
            CREATE OR REPLACE TABLE analytics.dim_company AS
            WITH keyed AS (
                SELECT *
                FROM clean.company_records
                WHERE name_norm <> ''
            )
            SELECT company_key,
                   -- a domain key groups branches of one company: take the most common branch name
                   -- a real name (2+ characters) when the group has one, so a stray 'A' never becomes the
                   -- company's name and the company does not flip in and out of the schema check
                   coalesce(CASE WHEN company_key LIKE 'd:%' THEN mode(name) FILTER (WHERE length(trim(name)) >= 2)
                                 ELSE arg_max(name, coalesce(confidence, 0.5)) FILTER (WHERE length(trim(name)) >= 2) END,
                            mode(name))                                AS company_name,
                   mode(country)                                     AS country,
                   mode(city)                                        AS city,
                   mode(category)                                    AS category,
                   max(website_domain)                               AS website_domain,
                   max(phone)                                        AS phone,
                   max(email)                                        AS email,
                   count(*)                                          AS place_records,
                   count(DISTINCT source)                            AS source_count,
                   list(DISTINCT source)                             AS sources,
                   avg(lat) AS lat, avg(lon) AS lon,
                   max(confidence)                                   AS best_confidence,
                   max(legal_name)                                   AS legal_name,
                   max(lei)                                          AS lei,
                   max(registration_number)                          AS registration_number,
                   max(legal_status)                                 AS legal_status,
                   max(industry)                                     AS industry,
                   max(employees)                                    AS employees,
                   min(founded)                                      AS founded,
                   max(isin)                                         AS isin,
                   max(last_refreshed)                               AS last_refreshed,
                   max(address)                                      AS address,
                   max(cr_or_700_number)                             AS cr_or_700_number,
                   max(trade_license_no)                             AS trade_license_no,
                   max(website)                                      AS website,
                   max(company_stage)                                AS company_stage,
                   max(head_count)                                   AS head_count,
                   arg_max(description, (CASE WHEN source LIKE 'team_%' THEN 3 WHEN source LIKE 'yello_%' THEN 2 ELSE 1 END) * 10000
                                        + length(description))       AS description,
                   min(collected_at)                                 AS first_seen_at,
                   max(collected_at)                                 AS last_seen_at
            FROM keyed
            GROUP BY company_key
        """)
        # gold/silver/bronze .companies: the agreed target schema, enforced (schema/warehouse_companies.sql).
        # 1) candidates in the target shape, 2) rows breaking a rule -> meta.rejected_companies,
        # 3) stable company_id from the id registry, 4) data level, 5) INSERT into that level's table.
        db.execute("""
            CREATE OR REPLACE TEMP TABLE company_candidates AS
            SELECT company_key,
                   trim(regexp_replace(lower(company_name), '[^a-z0-9؀-ۿ]+', ' ', 'g')) AS normalized_name,
                   company_name, country, city,
                   coalesce(industry, category)                      AS industry,
                   coalesce(cr_or_700_number, CASE WHEN country = 'SA' AND regexp_full_match(registration_number, '[0-9]{10}')
                                                   THEN registration_number END) AS cr_or_700_number,
                   trade_license_no,
                   website_domain                                    AS domain,
                   coalesce(website, 'https://' || website_domain)   AS website,
                   email, e164(phone, country) AS phone, company_stage,
                   coalesce(head_count, CASE WHEN employees IS NULL THEN NULL
                        WHEN employees <= 10 THEN '1-10' WHEN employees <= 50 THEN '11-50' WHEN employees <= 200 THEN '51-200'
                        WHEN employees <= 500 THEN '201-500' WHEN employees <= 1000 THEN '501-1000'
                        WHEN employees <= 5000 THEN '1001-5000' ELSE '5001+' END) AS head_count,
                   clean_desc(description, company_name)             AS description, address, lat, lon,
                   CASE WHEN (e164(phone, country) IS NOT NULL OR email IS NOT NULL) AND website_domain IS NOT NULL
                             AND (city IS NOT NULL OR address IS NOT NULL OR lat IS NOT NULL) THEN 'high'
                        WHEN e164(phone, country) IS NOT NULL OR email IS NOT NULL THEN 'medium'
                        ELSE 'seed' END                              AS outreach_readiness,
                   0                                                 AS signal_count,
                   source_count,
                   strftime(coalesce(first_seen_at, last_refreshed::TIMESTAMP, current_timestamp::TIMESTAMP), '%Y-%m-%dT%H:%M:%SZ') AS first_seen_at,
                   strftime(coalesce(last_seen_at, last_refreshed::TIMESTAMP, current_timestamp::TIMESTAMP), '%Y-%m-%dT%H:%M:%SZ') AS last_seen_at
            FROM analytics.dim_company
        """)
        load_companies(db)
        db.execute("""
            CREATE OR REPLACE TABLE analytics.company_sources AS
            SELECT company_key,
                   source, source_record_id, strftime(collected_at, '%Y-%m-%dT%H:%M:%SZ') AS collected_at, source_url
            FROM clean.company_records WHERE name_norm <> ''
        """)

    signal_parts = []
    if table_exists(db, "clean", "news"):
        signal_parts.append(
            "SELECT NULL AS company_key, coalesce(" + case_from_rules(SIGNAL_RULES, "headline || ' ' || coalesce(teaser, '')") +
            ", 'news') AS signal_type, " + case_from_rules(COUNTRY_RULES, "headline || ' ' || coalesce(teaser, '')") +
            " AS country, headline AS evidence, link AS evidence_url, source, published_text, collected_at FROM clean.news"
        )
    if table_exists(db, "clean", "exhibitors"):
        signal_parts.append(
            "SELECT NULL, 'trade_show', 'AE', 'Gulfood exhibitor: ' || company_name, evidence_url, source, NULL, collected_at FROM clean.exhibitors"
        )
    if table_exists(db, "clean", "job_posts"):
        columns = []
        for row in db.execute("DESCRIBE clean.job_posts").fetchall():
            columns.append(row[0])
        title = "job_title" if "job_title" in columns else ("text" if "text" in columns else "NULL")
        link = "job_link" if "job_link" in columns else ("link" if "link" in columns else "_url")
        signal_parts.append(
            "SELECT NULL, 'hiring', NULL, " + title + ", " + link + ", source, NULL, CAST(_collected_at AS TIMESTAMP) FROM clean.job_posts"
        )
    if table_exists(db, "clean", "listed_companies"):
        signal_parts.append(
            "SELECT NULL, 'listed_company', country, 'Listed on ' || exchange || ': ' || company_name, evidence_url, source, NULL, collected_at FROM clean.listed_companies"
        )
    # team buying signals (harness/ingest.py --kind signals): company_ref points at a row of the team's company file
    key_expr = "r.company_key"
    signal_views = [r[0] for r in db.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'raw' AND table_name LIKE 'signals_team_%'").fetchall()]
    for source_id in sorted(signal_views):
        if not table_exists(db, "clean", "company_records"):
            continue
        team_source = "team_" + source_id[len("signals_team_"):]
        signal_parts.append(
            "SELECT " + key_expr + " AS company_key, CAST(s.signal_type AS VARCHAR) AS signal_type, "
            "CAST(s.country AS VARCHAR) AS country, "
            "concat_ws(' | ', CAST(s.signal_title AS VARCHAR), CAST(s.signal_evidence AS VARCHAR)) AS evidence, "
            "CAST(s.source_url AS VARCHAR) AS evidence_url, '" + source_id + "' AS source, "
            "CAST(s.signal_date AS VARCHAR) AS published_text, try_cast(s.collected_at AS TIMESTAMP) AS collected_at "
            "FROM raw." + source_id + " s LEFT JOIN clean.company_records r ON r.source = '" + team_source + "' "
            "AND r.name_norm <> '' AND r.source_record_id = CAST(s._company_submission AS VARCHAR) || ':' || CAST(s.company_ref AS VARCHAR)"
        )
    if signal_parts:
        db.execute("CREATE OR REPLACE TABLE analytics.fact_signal AS " + " UNION ALL ".join(signal_parts))
        for level in LEVELS:
            if table_exists(db, level, "companies"):
                db.execute("""
                    UPDATE """ + level + """.companies c SET signal_count = s.n
                    FROM (SELECT company_key, count(*) AS n FROM analytics.fact_signal WHERE company_key IS NOT NULL GROUP BY 1) s
                    WHERE c.company_key = s.company_key
                """)

    if table_exists(db, "analytics", "dim_company"):
        website_join = ""
        website_cols = "FALSE AS has_website_evidence, NULL AS public_emails"
        if table_exists(db, "clean", "website_pages"):
            website_join = """LEFT JOIN (
                    SELECT domain, TRUE AS has_site, flatten(list(company_emails)) AS emails
                    FROM clean.website_pages GROUP BY domain
                ) w ON w.domain = c.website_domain"""
            website_cols = "coalesce(w.has_site, FALSE) AS has_website_evidence, list_distinct(w.emails) AS public_emails"
        db.execute("""
            CREATE OR REPLACE TABLE analytics.lead_view AS
            SELECT c.*, l.data_level, """ + website_cols + """,
                   -- simple, explainable score (0-100); the scoring agent can replace it
                   least(100,
                       20 * (c.website_domain IS NOT NULL)::INT +
                       15 * (c.phone IS NOT NULL)::INT +
                       10 * (c.email IS NOT NULL)::INT +
                       15 * least(c.source_count - 1, 2) +
                       20 * coalesce(c.best_confidence, 0.5) +
                       10 * (c.lei IS NOT NULL OR c.isin IS NOT NULL)::INT
                   """ + ("+ 15 * coalesce(w.has_site, FALSE)::INT" if website_join else "") + """) AS lead_score
            FROM analytics.dim_company c
            LEFT JOIN (SELECT company_key, data_level FROM analytics.companies) l ON l.company_key = c.company_key """ + website_join)


def build_meta(db, sources, raw_views):
    db.execute("CREATE SCHEMA IF NOT EXISTS meta")
    rows = []
    for source_id in sources:
        spec = sources[source_id]
        count = 0
        if source_id in raw_views:
            count = db.execute("SELECT count(*) FROM raw." + source_id).fetchone()[0]
        size = storage.folder_size_bytes(os.path.join(config.RAW_DIR, source_id)) + \
            storage.folder_size_bytes(os.path.join(config.SNAPSHOT_DIR, source_id))
        verify_path = os.path.join(config.REPORT_DIR, "verify_" + source_id + ".json")
        verified = None
        rejected = None
        if os.path.exists(verify_path):
            with open(verify_path, encoding="utf-8") as f:
                report = json.load(f)
            verified = report.get("verified")
            rejected = report.get("rejected")
        rows.append((source_id, spec.get("title", ""), spec.get("group", ""), spec.get("kind", ""),
                     str(spec.get("signal", "")), str(spec.get("licence", "")), count,
                     round(size / 1024 / 1024, 3), verified, rejected))
    db.execute("""CREATE OR REPLACE TABLE meta.source_catalog (
        source VARCHAR, title VARCHAR, grp VARCHAR, kind VARCHAR, signal VARCHAR, licence VARCHAR,
        rows_in_warehouse BIGINT, size_mb DOUBLE, verified_records BIGINT, rejected_records BIGINT)""")
    db.executemany("INSERT INTO meta.source_catalog VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)


def main():
    sources = source_defs.load_sources()     # sources.yaml + agent-built sources (sources.agent.yaml)
    # team submissions written by harness/ingest.py: every data/raw/team_<name>/ folder is a source
    for folder in sorted(glob.glob(os.path.join(config.RAW_DIR, "team_*"))):
        name = os.path.basename(folder)
        if os.path.isdir(folder) and name not in sources:
            sources[name] = {"title": "Team submission: " + name[5:], "group": "team", "kind": "team_file",
                             "licence": "internal"}
    for folder in sorted(glob.glob(os.path.join(config.RAW_DIR, "signals_team_*"))):
        name = os.path.basename(folder)
        if os.path.isdir(folder) and name not in sources:
            sources[name] = {"title": "Team buying signals: " + name[13:], "group": "team", "kind": "team_signals",
                             "licence": "internal", "signal": True}
    os.makedirs(os.path.dirname(config.WAREHOUSE_PATH), exist_ok=True)
    # build into a new file and swap it in only when everything passed: a failed build
    # (a broken rule in schema/warehouse_companies.sql, a bad file) leaves the live warehouse as it was
    building = config.WAREHOUSE_PATH + ".building"
    for leftover in (building, building + ".wal"):
        if os.path.exists(leftover):
            os.remove(leftover)
    db = duckdb.connect(building)
    # stay inside a small Docker VM: cap memory, spill big sorts/joins to disk
    db.execute("SET memory_limit = '2500MB'; SET threads = 4; SET preserve_insertion_order = false")
    db.execute("SET temp_directory = '" + os.path.join(tempfile.gettempdir(), "duckdb_spill").replace("\\", "/") + "'")
    try:
        db.execute("SET lambda_syntax = 'ENABLE_SINGLE_ARROW'")  # newer DuckDB; older versions do not know the setting
    except duckdb.Error:
        pass
    try:
        create_macros(db)
        raw_views = build_raw(db, sources)
        build_clean(db, raw_views, sources)
        build_companies(db)
        build_meta(db, sources, raw_views)
        summary = {}
        for row in db.execute("SELECT table_schema, table_name FROM information_schema.tables ORDER BY 1, 2").fetchall():
            name = row[0] + "." + row[1]
            summary[name] = db.execute("SELECT count(*) FROM " + name).fetchone()[0]
        db.close()
    except BaseException:
        db.close()
        for leftover in (building, building + ".wal"):
            if os.path.exists(leftover):
                os.remove(leftover)
        print("BUILD FAILED: the live warehouse was not changed", file=sys.stderr)
        raise
    try:
        os.replace(building, config.WAREHOUSE_PATH)
    except PermissionError:
        print("BUILD OK but " + config.WAREHOUSE_PATH + " is open in another program; close it and rename " +
              building + " to replace it", file=sys.stderr)
        sys.exit(3)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
