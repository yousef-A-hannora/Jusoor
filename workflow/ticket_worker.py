"""Service `ticket-worker`: the profiler, the identifier and the follow-up, away from the API request.

    profile    ticket  -> CompanyProfile, or questions for the client (needs_input)      then: match
    match      ticket  -> gold companies that fit, saved as the ticket's leads            then: score, one per lead
    follow_up  company -> it just became gold: which watched tickets does it fit?         then: score

    python -m workflow.ticket_worker        (JUSOOR_PG_DSN; OPENROUTER_API_KEY for the LLM versions)
"""

import asyncio
import logging
import os

from openai import APITimeoutError, OpenAIError, RateLimitError
from psycopg.types.json import Jsonb

from agents.identifier import search
from agents.identifier.matcher import MIN_FIT, LeadMatcherAgent
from agents.profiler.agent import CompanyProfilerAgent
from agents.profiler.offline import OfflineProfileExtractor, fold
from agents.profiler.scraper import ScraplingWebsiteScraper
from agents.scorer import silver
from agents.scorer.rubric import RubricBuilder
from shared import mq, tickets
from shared.config import get_settings, pg_dsn
from shared.db.collector_repository import CollectorLeadRepository
from shared.db.duckdb_repository import normalize_country_codes
from shared.schemas.input_schemas import CompanyInput, ProfilerSession
from shared.schemas.lead_schemas import LeadRecord
from shared.schemas.output_schemas import CompanyProfile
from shared.service import Service, start
from shared.tracing import ticket_trace_session

logger = logging.getLogger("jusoor.ticket_worker")
STARTED = ("queued", "profiling")          # 'profiling': a worker died half way and the job came back


def use_llm():
    return bool(os.environ.get("OPENROUTER_API_KEY"))


def load_ticket(conn, ticket_id):
    return conn.execute("""SELECT t.*, p.profile FROM app.tickets t LEFT JOIN app.profiles p USING (profile_id)
                           WHERE ticket_id = %s""", (ticket_id,)).fetchone()


# ---------- profile ----------
def make_profiler():
    if use_llm():
        from agents.profiler.extractor import ProfileExtractor
        extractor = ProfileExtractor()
    else:
        extractor = OfflineProfileExtractor()
    return CompanyProfilerAgent(scraper=ScraplingWebsiteScraper(max_pages=get_settings().max_pages), extractor=extractor)


@ticket_trace_session
async def profile(job, service, profiler=None):
    ticket_id = job["key"]
    ticket = await service.db(load_ticket, ticket_id)
    if ticket is None:
        return None
    if not await service.db(tickets.advance, ticket_id, "profiling", *STARTED):
        return None                                          # cancelled
    profiler = profiler or make_profiler()
    kept = ticket["session"] or {}
    try:
        coro = (
            profiler.resume(ProfilerSession.model_validate(kept["session"]), kept["answers"])
            if kept.get("answers")
            else profiler.start(CompanyInput.model_validate(ticket["input"]))
        )
        result = await asyncio.wait_for(coro, timeout=30.0)
    except (RateLimitError, APITimeoutError, asyncio.TimeoutError, OpenAIError, ValueError) as exc:
        logger.warning("Profiler LLM unavailable/slow (%s); falling back to OfflineProfileExtractor.", exc)
        offline_profiler = CompanyProfilerAgent(
            scraper=ScraplingWebsiteScraper(max_pages=get_settings().max_pages),
            extractor=OfflineProfileExtractor(),
        )
        if kept.get("answers"):
            result = await offline_profiler.resume(ProfilerSession.model_validate(kept["session"]), kept["answers"])
        else:
            result = await offline_profiler.start(CompanyInput.model_validate(ticket["input"]))

    def save(conn):
        if result.status == "needs_input":
            if tickets.advance(conn, ticket_id, "needs_input", "profiling"):
                conn.execute("UPDATE app.tickets SET session = %s WHERE ticket_id = %s",
                             (Jsonb({"session": result.session.model_dump(mode="json"),
                                     "questions": [q.model_dump() for q in result.questions]}), ticket_id))
            return
        if not tickets.advance(conn, ticket_id, "matching", "profiling"):
            return
        conn.execute("SELECT 1 FROM app.users WHERE user_id = %s FOR UPDATE", (ticket["user_id"],))
        row = conn.execute(
            """INSERT INTO app.profiles (user_id, version, profile)
               SELECT %s, coalesce(max(version), 0) + 1, %s FROM app.profiles WHERE user_id = %s
               RETURNING profile_id""",
            (ticket["user_id"], Jsonb(result.profile.model_dump(mode="json")), ticket["user_id"])).fetchone()
        conn.execute("UPDATE app.tickets SET profile_id = %s, session = NULL WHERE ticket_id = %s",
                     (row["profile_id"], ticket_id))
        mq.put(conn, "match", ticket_id, priority=1)

    return save


# ---------- match ----------
def make_matcher(repository=None):
    return LeadMatcherAgent(repository=repository, api_key=None if use_llm() else "", by_meaning=False)


@ticket_trace_session
async def match(job, service):
    ticket_id = job["key"]
    ticket = await service.db(load_ticket, ticket_id)
    if ticket is None or ticket["status"] != "matching":
        return None
    client = CompanyProfile.model_validate(ticket["profile"])
    plan = await make_matcher().make_plan(client, use_llm=use_llm())
    from shared import plans as user_plans

    plan_status = await service.db(user_plans.get_plan_status, ticket["user_id"])
    if plan_status.get("configured"):
        allowed = {c.upper() for c in (plan_status.get("allowed_countries") or [])}
        planned = set(normalize_country_codes(plan.get("countries") or []))
        constrained = sorted(planned & allowed) or sorted(allowed)
        plan["countries"] = constrained
    try:
        gold_leads = await service.db(by_meaning, client, plan, ticket["target_leads"])
    except (OpenAIError, RuntimeError) as problem:
        logger.warning("the embedding API does not answer (%s): matching by words", problem)
        gold_leads = await by_words(client, plan, ticket["target_leads"], service)

    silver_leads = []
    threshold = min(silver.SILVER_BACKFILL_THRESHOLD, ticket["target_leads"])
    if len(gold_leads) < threshold:
        needed = min(ticket["target_leads"], silver.SILVER_BACKFILL_THRESHOLD) - len(gold_leads)
        client_scale_tier = RubricBuilder().build_offline(client).scale_tier
        exclude_ids = {company_id for company_id, *_ in gold_leads}
        silver_leads = await service.db(
            lambda conn: silver.find_silver_backfill(
                conn,
                client,
                plan,
                needed=needed,
                exclude_ids=exclude_ids,
                client_scale_tier=client_scale_tier,
            )
        )

    rows = [
        (company_id, rank, fit, reason, "gold", None)
        for rank, (company_id, fit, reason) in enumerate(gold_leads, 1)
    ]
    start_rank = len(rows) + 1
    rows.extend(
        (company_id, rank, fit, reason, "silver_plus", scale)
        for rank, (company_id, fit, reason, scale) in enumerate(silver_leads, start_rank)
    )
    silver_ids = [company_id for company_id, *_ in silver_leads]

    def save(conn):
        if not tickets.advance(conn, ticket_id, "scoring", "matching"):
            return
        conn.execute("""UPDATE app.tickets SET search_plan = %s, watch_until = now() + make_interval(days => %s)
                        WHERE ticket_id = %s""", (Jsonb(plan), tickets.WATCH_DAYS, ticket_id))
        tickets.add_leads(conn, ticket_id, rows, first_batch=True)
        # Priority-1 enrich flywheel: queue enrich jobs for Silver+ leads that have a non-social website
        if silver_ids:
            enrichable = conn.execute(
                """SELECT c.company_id, c.domain, c.website
                   FROM core.companies c
                   WHERE c.company_id = ANY(%s)
                     AND c.website IS NOT NULL
                     AND NOT EXISTS (SELECT 1 FROM core.enrichment_state e WHERE e.company_id = c.company_id
                                     AND (e.next_try_at IS NULL OR e.next_try_at > now()))
                     AND NOT EXISTS (SELECT 1 FROM work.jobs j WHERE j.kind = 'enrich' AND j.key = c.company_id::text
                                     AND j.state IN ('queued', 'running'))
                     """ + tickets.OPT_OUT_FILTER,
                (silver_ids,),
            ).fetchall()
            to_enrich = [
                (r["company_id"], 0)
                for r in enrichable
                if silver.has_corporate_domain(r["domain"], r["website"])
            ]
            if to_enrich:
                mq.put_many(conn, "enrich", to_enrich, priority=1)
        tickets.close_if_done(conn, ticket_id)               # no gold company fits yet: done, and watched

    return save


def by_meaning(conn, client, plan, wanted):
    """[(company_id, fit, reason)]: the companies closest in meaning to the client's buyer types."""
    def is_wrong(company):
        return (company["company_name"].strip().lower() == client.company_name.strip().lower()
                or (not use_llm() and own_category(client, company["industry"] or "")))

    countries = sorted(normalize_country_codes(plan["countries"]))
    found = search.search(conn, search.buyers(plan), countries, wanted, is_wrong)
    return [(company_id, similarity, "تطابق وصف العميل المثالي" if buyer == plan.get("ideal_buyer")
             else "تطابق فئة المشتري: " + buyer) for company_id, similarity, buyer in found]


async def by_words(client, plan, wanted, service):
    """The same by shared words, for when the embedding API does not answer."""
    repository = await asyncio.to_thread(CollectorLeadRepository, service.dsn or pg_dsn())
    try:
        matcher = make_matcher(repository)
        # The need scorer judges every lead with the LLM; doing it here too would keep the client waiting twice.
        # Without an LLM the client's competitors are dropped below, so ask for more first.
        response = await matcher.match(client, total_leads=wanted if use_llm() else 2 * wanted, use_llm=False, plan=plan)
    finally:
        repository.close()
    leads = [x for x in response.leads if use_llm() or not own_category(client, x.category)]
    allowed_codes = set(normalize_country_codes(plan.get("countries") or []))
    if allowed_codes:
        leads = [x for x in leads if set(normalize_country_codes([x.country])) & allowed_codes]
    leads = leads[:wanted]
    ids = await service.db(company_ids, [x.id for x in leads])
    return [(ids[x.id], x.fit_score, x.explanation) for x in leads if x.id in ids]


def company_ids(conn, keys):
    rows = conn.execute(
        "SELECT c.company_key, c.company_id FROM core.companies c WHERE c.company_key = ANY(%s) "
        + tickets.OPT_OUT_FILTER,
        (keys,),
    )
    return {row["company_key"]: row["company_id"] for row in rows}


def own_category(client, category):
    """Without an LLM: a company in the client's own category is taken for a competitor."""
    return fold(category) == fold(client.primary_domain)


# ---------- follow_up ----------
def watching(conn, company_id):
    """(the company, tickets that searched before it became gold and either do not have it or have it as silver_plus)."""
    company = conn.execute(
        "SELECT c.* FROM core.companies c WHERE c.company_id = %s AND c.data_level = 'gold' "
        + tickets.OPT_OUT_FILTER,
        (company_id,),
    ).fetchone()
    if company is None:
        return None, []
    return company, conn.execute(
        """SELECT t.ticket_id, t.search_plan, p.profile,
                  (SELECT coalesce(max(rank), 0) FROM app.ticket_leads WHERE ticket_id = t.ticket_id) AS last_rank,
                  EXISTS (SELECT 1 FROM app.ticket_leads l
                          WHERE l.ticket_id = t.ticket_id AND l.company_id = %s AND l.lead_tier = 'silver_plus') AS already_silver
           FROM app.tickets t JOIN app.profiles p USING (profile_id)
           WHERE t.status IN ('scoring', 'done') AND t.watch_until > now()
             AND t.created_at < (SELECT max(changed_at) FROM analytics.level_changes
                                 WHERE company_id = %s AND to_level = 'gold')
             AND NOT EXISTS (SELECT 1 FROM app.ticket_leads l
                             WHERE l.ticket_id = t.ticket_id AND l.company_id = %s AND l.lead_tier = 'gold')""",
        (company_id, company_id, company_id)).fetchall()


async def follow_up(job, service):
    company, open_tickets = await service.db(watching, int(job["key"]))
    if not open_tickets:
        return None
    lead = LeadRecord(id=company["company_key"], tier="golden", company_name=company["company_name"],
                      category=company["industry"] or "Uncategorized", country=company["country"],
                      location=company["city"] or company["address"] or company["country"],
                      description=company["description"], email=company["email"], phone=company["phone"],
                      website=company["website"], domain=company["domain"], address=company["address"])
    matcher, found = make_matcher(), []
    for ticket in open_tickets:
        plan_codes = set(normalize_country_codes((ticket.get("search_plan") or {}).get("countries") or []))
        if plan_codes and not (set(normalize_country_codes([company["country"]])) & plan_codes):
            continue
        client = CompanyProfile.model_validate(ticket["profile"])
        fit, explanation = matcher.fit(lead, client, ticket["search_plan"])
        same = client.company_name.strip().lower() == lead.company_name.strip().lower()
        if ticket.get("already_silver") or (fit >= MIN_FIT and not same and (use_llm() or not own_category(client, lead.category))):
            found.append((ticket, max(fit, MIN_FIT) if ticket.get("already_silver") else fit, explanation))

    def save(conn):
        for ticket, fit, explanation in found:
            if ticket.get("already_silver"):
                tickets.promote_lead(conn, ticket["ticket_id"], company["company_id"], fit, explanation)
            else:
                tickets.add_leads(conn, ticket["ticket_id"],
                                  [(company["company_id"], ticket["last_rank"] + 1, fit, explanation)], first_batch=False)

    return save


def ticket_failed(conn, job, error):
    tickets.fail(conn, job["key"], error)


def make_service(dsn=None, slots=4):
    return Service("ticket-worker", {"profile": profile, "match": match, "follow_up": follow_up},
                   on_failed={"profile": ticket_failed, "match": ticket_failed}, slots=slots, dsn=dsn)


async def main():
    await make_service().run()


if __name__ == "__main__":
    start(main())
