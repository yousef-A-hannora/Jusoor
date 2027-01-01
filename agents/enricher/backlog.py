"""Which companies the enricher works on next. Small batches, so the order follows what clients ask for today.

    1  what clients searched for and did not get enough of: their industries and countries
    2  bronze with contact and description: only the industry is missing, no website to read
    3  silver B2B with a website: only the description is missing
    4  bronze with a website
    5  silver and bronze B2B without a website: the adaptive engine searches for one
Consumer places (restaurants, shops, clinics) wait."""

import os

from shared import admin, llm, mq
from shared.config import use_collector
from shared.db.duckdb_repository import normalize_country_codes
from shared.tickets import OPT_OUT_FILTER

use_collector()
from harness.collector.pipeline import enricher_approved  # noqa: E402

BATCH = 500
ADAPTIVE = os.environ.get("ENRICHER_ENGINE", "adaptive") != "site"
TRIAL = int(os.environ.get("ENRICHER_TRIAL", "200"))     # companies before a person approves (RULES.md)

CONSUMER = (r"restaurant|cafe|café|coffee|dining|\ybar\y|juice|bakery|dessert|ice.cream|pizza|burger|food.truck|salon|barber|"
            r"\yspa\y|beauty|nail|tattoo|massage|gym|fitness|sport|pharmacy|clinic|dentist|dental|doctor|hospital|"
            r"health.care|medical.center|veterinar|\ypet|store|shop|boutique|supermarket|grocery|\ymall\y|retail|jewel|"
            r"florist|flower|hotel|resort|hostel|lodging|landmark|historic|museum|\ypark\y|beach|cinema|entertainment|"
            r"night|wedding|laundry|gas.station|fuel|parking|tour|preschool|kindergarten|school|college|university|"
            r"government|mosque|church|worship|embassy|police|post.office|library|amenity=|leisure=|tourism=")

FREE = """NOT EXISTS (SELECT 1 FROM core.enrichment_state e WHERE e.company_id = c.company_id
                      AND (e.next_try_at IS NULL OR e.next_try_at > now()))
          AND NOT EXISTS (SELECT 1 FROM work.jobs j WHERE j.kind = 'enrich' AND j.key = c.company_id::text
                          AND j.state IN ('queued', 'running'))
          """ + OPT_OUT_FILTER
ONLY_INDUSTRY = ("c.data_level = 'bronze' AND (c.phone IS NOT NULL OR c.email IS NOT NULL)"
                 " AND c.description IS NOT NULL AND c.industry IS NULL")
GROUPS = [
    (2, ONLY_INDUSTRY),
    (3, "c.data_level = 'silver' AND c.website IS NOT NULL AND c.industry !~* %(consumer)s"),
    (4, "c.data_level = 'bronze' AND c.website IS NOT NULL AND coalesce(c.industry, '') !~* %(consumer)s"),
]
NO_WEBSITE = (5, "c.data_level IN ('silver', 'bronze') AND c.website IS NULL AND c.industry !~* %(consumer)s")


def pick(conn, where, limit, *, focus_where="", focus_params=None, **params):
    extra = f" AND {focus_where}" if focus_where else ""
    return [row["company_id"] for row in conn.execute(
        "SELECT c.company_id FROM core.companies c WHERE " + where + extra + " AND " + FREE
        + " ORDER BY CASE c.country WHEN 'AE' THEN 0 WHEN 'KW' THEN 1 WHEN 'SA' THEN 2 WHEN 'EG' THEN 3 ELSE 4 END,"
        + " c.company_id LIMIT %(limit)s",
        {"consumer": CONSUMER, "limit": limit, **(focus_params or {}), **params}).fetchall()]


ENOUGH = 100          # leads of one search; with fewer, its industries are enriched first


def demand(conn, limit, *, focus_where="", focus_params=None):
    """Companies in the industries and countries of watched tickets that have fewer than ENOUGH leads."""
    if conn.execute("SELECT to_regclass('app.tickets') AS t").fetchone()["t"] is None:
        return []
    found = []
    for ticket in conn.execute(
            """SELECT t.search_plan FROM app.tickets t
               WHERE t.status IN ('scoring', 'done') AND t.watch_until > now()
                 AND (SELECT count(*) FROM app.ticket_leads l WHERE l.ticket_id = t.ticket_id) < %s
               ORDER BY t.created_at DESC LIMIT 20""", (ENOUGH,)).fetchall():
        plan = ticket["search_plan"]
        words = [w for w in plan["priority_keywords"] if len(w) >= 4][:15]
        countries = normalize_country_codes(plan["countries"])
        if words and countries and len(found) < limit:
            found += pick(conn, """c.data_level IN ('silver', 'bronze') AND c.website IS NOT NULL
                                   AND c.country = ANY(%(countries)s) AND c.industry ILIKE ANY(%(words)s)""",
                          min(limit - len(found), limit // 4 or 1),
                          focus_where=focus_where, focus_params=focus_params,
                          countries=list(countries), words=["%" + w + "%" for w in words])
    return list(dict.fromkeys(found))


def top_up(conn):
    """Add work when the queue is nearly empty, honoring admin guidance mode. Returns the number of companies added."""
    ctrl = admin.get_agent_control(conn, use_cache=True)
    if not ctrl["enabled"]:
        return 0
    focus_where, focus_params = admin.scope_sql_filter(
        ctrl["mode"], ctrl["target_country"], ctrl["target_category"], alias="c"
    )
    jobs = conn.execute("""SELECT count(*) AS n, count(*) FILTER (WHERE state = 'queued' AND run_after > now()) AS later
                           FROM work.jobs WHERE kind = 'enrich' AND state IN ('queued', 'running')""").fetchone()
    waiting, later = jobs["n"], jobs["later"]
    # Jobs put off (no web search, no LLM money) do not stop the others; a whole batch of them does, else the queue has no end.
    room = BATCH - (waiting - later) if waiting - later < BATCH // 5 and later < BATCH else 0
    if not enricher_approved():
        used = conn.execute("SELECT count(*) AS n FROM core.enrichment_state").fetchone()["n"] + waiting
        room = min(room, TRIAL - used)
    added = 0
    # without an LLM nobody can choose the industry, so that group waits
    groups = [group for group in [*GROUPS, *([NO_WEBSITE] if ADAPTIVE else [])] if group[1] != ONLY_INDUSTRY or llm.available()]
    for priority, where in [(1, None), *groups]:
        if added >= room:
            break
        limit = room - added
        if (priority, where) == NO_WEBSITE:          # they wait while the search is broken: leave room for the other groups
            limit = min(limit, BATCH // 2 - later)
            if limit <= 0:
                break
        ids = (
            demand(conn, room, focus_where=focus_where, focus_params=focus_params)
            if where is None
            else pick(conn, where, limit, focus_where=focus_where, focus_params=focus_params)
        )
        mq.put_many(conn, "enrich", [(company_id, 0) for company_id in ids], priority=priority)
        added += len(ids)
    return added
