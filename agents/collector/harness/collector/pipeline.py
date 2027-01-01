"""staging.records -> core.companies, one writer. For each record: clean, key, merge with the company
already there (keep company_id, fill only empty fields), link the source, recompute the level, log a level change.
A company that is gold gets an `embed` job (work.jobs) when it is new or its text changed."""

import json
import os

from harness import sources, storage
from harness.collector import clean, people

FIELDS = ["normalized_name", "company_name", "country", "city", "industry", "cr_or_700_number", "trade_license_no",
          "domain", "website", "email", "phone", "company_stage", "head_count", "description", "address", "lat", "lon",
          "industry_source"]


LEVEL_RANK = {"bronze": 0, "silver": 1, "gold": 2}
DISCOVERY_SOURCE = "web_discovery"          # company sites found by search (worker.DISCOVERY_SOURCE)
ENRICHER_SOURCE = "agent4_enrichment"       # agents/enricher: records carry _company_id
EMBEDDED = ("company_name", "industry", "description", "city")     # what agents/embedder reads


def merged(old, new):
    """Fill only empty fields. The level never goes down: 824 companies from the DuckDB warehouse are silver or
    gold without an industry in their row (their level came from source data), and a merge must not demote them."""
    out = dict(old)
    if old.get("industry_source") == "search_category" and new.get("industry_source") == "page":
        out["industry"], out["industry_source"] = None, None      # the company's own page beats the search category
    for field in FIELDS:
        if field == "industry_source":
            continue                                               # moves together with industry
        if out.get(field) in (None, "") and new.get(field) not in (None, ""):
            out[field] = new[field]
            if field == "industry":
                out["industry_source"] = new.get("industry_source")
    level = clean.data_level(out)
    out["data_level"] = level if LEVEL_RANK[level] >= LEVEL_RANK.get(old.get("data_level"), 0) else old["data_level"]
    out["outreach_readiness"] = clean.readiness(out)
    return out


def find_company(conn, rec, company_id=None):
    """The company a record belongs to, locked, or None for a new one.

    The key of a company without a website is made from its name, and changes once it has a domain. So a record of the
    enricher says which company it is about (company_id), and any record with a domain also finds the company that got
    this domain from the enricher and still has its name key. Without this, both would create the company twice."""
    if company_id is not None:
        return conn.execute("SELECT * FROM core.companies WHERE company_id = %s FOR UPDATE", (company_id,)).fetchone()
    old = conn.execute("SELECT * FROM core.companies WHERE company_key = %s FOR UPDATE", (rec["company_key"],)).fetchone()
    if old is None and rec.get("domain"):
        old = conn.execute("""SELECT * FROM core.companies WHERE domain = %s AND country = %s AND company_key LIKE 'n:%%'
                              ORDER BY company_id LIMIT 1 FOR UPDATE""", (rec["domain"], rec["country"])).fetchone()
    return old


def drop_taken_domain(conn, rec, old, source_url):
    """The enricher found a website that another company already has: probably the same company twice. Never merged
    automatically: the domain is left out and kept as a conflict for a person."""
    if not rec.get("domain") or old["domain"]:
        return
    other = conn.execute("SELECT company_id FROM core.companies WHERE domain = %s AND country = %s AND company_id <> %s",
                         (rec["domain"], old["country"], old["company_id"])).fetchone()
    if other:
        conn.execute("""INSERT INTO core.enrichments (company_id, field, value, source_url, snippet, confidence, status)
                        VALUES (%s, 'website', %s, %s, %s, 0, 'conflict') ON CONFLICT DO NOTHING""",
                     (old["company_id"], rec["domain"], source_url or "https://" + rec["domain"],
                      "company " + str(other["company_id"]) + " already has this domain"))
        rec["domain"], rec["website"] = None, None


def _is_opted_out(conn, domain, company_key=None):
    """True when domain/subdomain or company_key is listed in meta.opt_out_companies (if table exists)."""
    if not domain and not company_key:
        return False
    reg = conn.execute("SELECT to_regclass('meta.opt_out_companies') AS t").fetchone()
    if not reg or reg["t"] is None:
        return False
    row = conn.execute(
        """SELECT 1 FROM meta.opt_out_companies o
           WHERE lower(%s::text) = o.domain OR right(lower(%s::text), length(o.domain) + 1) = '.' || o.domain
              OR o.company_key = %s::text
           LIMIT 1""",
        (domain, domain, company_key),
    ).fetchone()
    return row is not None


def process_one(conn, row):
    raw = row["record"]
    rec, reasons = clean.to_company(raw)
    source = row["source"]
    source_url = raw.get("source_url") or raw.get("_url")
    if rec is None:
        conn.execute("""INSERT INTO meta.rejected_companies (record_id, source, company_name, country, reason, source_url)
                        VALUES (%s, %s, %s, %s, %s, %s)""",
                     (row["record_id"], source, str(raw.get("company_name") or "")[:300], raw.get("country"),
                      "; ".join(reasons), source_url))
        return "rejected"
    if _is_opted_out(conn, rec.get("domain"), rec.get("company_key")):
        return "opted_out"
    old = find_company(conn, rec, raw.get("_company_id"))
    if old is None and raw.get("_company_id") is not None:
        return "company_gone"
    if old is not None:
        rec["company_key"] = old["company_key"]
        if raw.get("_company_id") is not None:
            drop_taken_domain(conn, rec, old, source_url)
    key = rec["company_key"]
    if old is None:
        columns = FIELDS + ["company_key", "data_level", "outreach_readiness"]
        conn.execute("INSERT INTO core.companies (" + ", ".join(columns) + ") VALUES ("
                     + ", ".join(["%s"] * len(columns)) + ")", [rec.get(c) for c in columns])
        new_id = conn.execute("SELECT company_id FROM core.companies WHERE company_key = %s", (key,)).fetchone()
        conn.execute("INSERT INTO analytics.level_changes (company_id, company_key, from_level, to_level) "
                     "VALUES (%s, %s, NULL, %s)", (new_id["company_id"], key, rec["data_level"]))
        result = "new_" + rec["data_level"]
    else:
        now = merged(old, rec)
        sets = FIELDS + ["data_level", "outreach_readiness"]
        conn.execute("UPDATE core.companies SET " + ", ".join(c + " = %s" for c in sets)
                     + ", last_seen_at = now() WHERE company_key = %s", [now.get(c) for c in sets] + [key])
        if now["data_level"] != old["data_level"]:
            conn.execute("INSERT INTO analytics.level_changes (company_id, company_key, from_level, to_level) "
                         "VALUES (%s, %s, %s, %s)", (old["company_id"], key, old["data_level"], now["data_level"]))
            result = "up_" + now["data_level"]
        else:
            result = "merged"
    queue_embedding(conn, key, old)
    inserted = conn.execute(
        """INSERT INTO analytics.company_sources (company_key, source, source_record_id, collected_at, source_url)
           VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING company_key""",
        (key, source, rec["source_record_id"], rec.get("collected_at"), source_url)).fetchone()
    if inserted and old is not None:
        conn.execute("UPDATE core.companies SET source_count = source_count + 1 WHERE company_key = %s", (key,))
    people.save(conn, rec, raw.get("decision_makers"), source, raw.get("_url") or source_url)
    return result


def queue_embedding(conn, key, old):
    """A gold company that is new, just became gold or changed its text: agents/embedder makes its vector, then the
    follow-up looks for clients it fits."""
    now = conn.execute("SELECT * FROM core.companies WHERE company_key = %s", (key,)).fetchone()
    if now is None or now["data_level"] != "gold":
        return
    if old is None or old["data_level"] != "gold" or any(old[f] != now[f] for f in EMBEDDED):
        conn.execute("INSERT INTO work.jobs (kind, key, priority) VALUES ('embed', %s, 5) ON CONFLICT DO NOTHING",
                     (str(now["company_id"]),))


def enricher_approved():
    """A person sets JUSOOR_ENRICHER_APPROVED=1 after checking the enricher's trial records."""
    return os.environ.get("JUSOOR_ENRICHER_APPROVED") == "1"


def held_sources():
    """Agent rules a person has not approved (harness/pipeline.py gated_sources): their trial rows are kept in
    staging, never put in the company tables, until the source is approved. The same for the enricher."""
    held = {sid for sid, spec in sources.load_sources().items() if isinstance(spec, dict) and sources.trial_only(spec)}
    return held if enricher_approved() else held | {ENRICHER_SOURCE}


def process(conn, limit=2000, held=None):
    """Process up to `limit` staged records (not the held ones). Safe across multiple collector instances via SKIP LOCKED."""
    counts = {}
    held = list(held_sources() if held is None else held)
    for _ in range(limit):
        record_id = None
        try:
            with conn.transaction():
                row = conn.execute(
                    """SELECT * FROM staging.records
                       WHERE processed_at IS NULL AND NOT (source = ANY(%s))
                       ORDER BY record_id LIMIT 1 FOR UPDATE SKIP LOCKED""",
                    (held,),
                ).fetchone()
                if row is None:
                    break
                record_id = row["record_id"]
                if isinstance(row["record"], str):
                    row["record"] = json.loads(row["record"])
                result = process_one(conn, row)
                conn.execute(
                    "UPDATE staging.records SET processed_at = now(), result = %s WHERE record_id = %s",
                    (result, record_id),
                )
        except Exception as error:                      # one bad record must not stop the pipeline
            if record_id is None:
                raise
            result = "error"
            conn.execute(
                "UPDATE staging.records SET processed_at = now(), result = %s WHERE record_id = %s",
                ("error: " + str(error)[:300], record_id),
            )
        counts[result] = counts.get(result, 0) + 1
    return counts


def stage(conn, source, site_id, record):
    conn.execute("INSERT INTO staging.records (source, site_id, record) VALUES (%s, %s, %s)",
                 (source, site_id, json.dumps(record, ensure_ascii=False, default=str)))


def people_from_saved_pages(conn, save=False):
    """Read the decision makers again in the company pages we saved (staging `_snapshot`): for a better reader, without visiting
    the sites. save=False only counts. Companies that opted out and people who asked to be removed stay out."""
    totals, last = {"pages": 0, "no_page_file": 0, "pages_with_people": 0, "people": 0, "saved": 0}, 0
    while True:
        rows = conn.execute(
            """SELECT r.record_id, r.record->>'_snapshot' AS sha, r.record->>'_url' AS url, c.*
               FROM staging.records r
               JOIN LATERAL (SELECT company_key FROM analytics.company_sources
                             WHERE source = r.source AND source_record_id = r.record->>'source_record_id' LIMIT 1) s ON true
               JOIN core.companies c USING (company_key)
               WHERE r.source = %s AND r.processed_at IS NOT NULL AND r.record_id > %s AND r.record->>'_snapshot' <> ''
               ORDER BY r.record_id LIMIT 500""", (DISCOVERY_SOURCE, last)).fetchall()
        if not rows:
            return totals
        for row in rows:
            last = row["record_id"]
            totals["pages"] += 1
            html = storage.read_snapshot(DISCOVERY_SOURCE, row["sha"])
            if html is None:
                totals["no_page_file"] += 1
                continue
            found = [p for p in people.extract(html, row["url"] or "") if people.clean(p, row)]
            if not found or _is_opted_out(conn, row["domain"], row["company_key"]):
                continue
            totals["pages_with_people"] += 1
            totals["people"] += len(found)
            if save:
                totals["saved"] += people.save(conn, row, found, DISCOVERY_SOURCE, row["url"])


def reprocess_discovery(conn, since, held=None):
    """Run the pages of company sites found by search (web_discovery) through the current cleaning rules again.
    Only companies first seen at or after `since` whose only source is web_discovery (never older warehouse rows),
    and never one that is in a client's ticket or was enriched, because rebuilding gives a new company_id;
    their rows are rebuilt from the raw pages in staging.records, so the level may go down as well as up."""
    in_ticket = ""
    if conn.execute("SELECT to_regclass('app.ticket_leads') AS t").fetchone()["t"]:
        in_ticket = "AND NOT EXISTS (SELECT 1 FROM app.ticket_leads l WHERE l.company_id = co.company_id)"
    with conn.transaction():
        keys = [r["company_key"] for r in conn.execute(
            """SELECT co.company_key FROM core.companies co
               WHERE co.first_seen_at >= %s
                 AND EXISTS (SELECT 1 FROM analytics.company_sources s
                             WHERE s.company_key = co.company_key AND s.source = %s)
                 AND NOT EXISTS (SELECT 1 FROM analytics.company_sources s
                                 WHERE s.company_key = co.company_key AND s.source <> %s)
                 AND NOT EXISTS (SELECT 1 FROM core.enrichment_state e WHERE e.company_id = co.company_id)
                 AND NOT EXISTS (SELECT 1 FROM core.enrichments e WHERE e.company_id = co.company_id)
               """ + in_ticket,
            (since, DISCOVERY_SOURCE, DISCOVERY_SOURCE)).fetchall()]
        if not keys:
            return {"companies": 0}
        before = {r["data_level"]: r["n"] for r in conn.execute(
            "SELECT data_level, count(*) AS n FROM core.companies WHERE company_key = ANY(%s) GROUP BY 1", (keys,))}
        ids = [r["source_record_id"] for r in conn.execute(
            "SELECT DISTINCT source_record_id FROM analytics.company_sources WHERE company_key = ANY(%s)", (keys,))]
        conn.execute("DELETE FROM analytics.level_changes WHERE company_key = ANY(%s)", (keys,))
        conn.execute("DELETE FROM analytics.company_sources WHERE company_key = ANY(%s)", (keys,))
        conn.execute("DELETE FROM core.decision_makers WHERE company_key = ANY(%s)", (keys,))
        conn.execute("DELETE FROM core.companies WHERE company_key = ANY(%s)", (keys,))
        records = conn.execute("""UPDATE staging.records SET processed_at = NULL, result = NULL
                                  WHERE source = %s AND record->>'source_record_id' = ANY(%s)""",
                               (DISCOVERY_SOURCE, ids)).rowcount
    totals = {}
    while True:
        counts = process(conn, 5000, held=held)
        if not counts:
            break
        for k, v in counts.items():
            totals[k] = totals.get(k, 0) + v
    return {"companies": len(keys), "records": records, "before": before, "results": totals}
