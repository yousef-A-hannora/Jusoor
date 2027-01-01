"""Service `scorer`: one job, one lead. Run as many instances as needed.

    python -m agents.scorer.service      (JUSOOR_PG_DSN; OPENROUTER_API_KEY for the LLM)

The rules score every lead, and the LLM reads it: two calls. SCORER_LLM_LEADS=0: rules only. Leads come when a client asks
for them, and each one is announced as soon as it is saved.
Live buying-signal search runs for the first SIGNAL_LEADS leads (0 = off) and caches checks for 30 days.
"""

import asyncio
import os
from collections import OrderedDict

from psycopg.types.json import Jsonb

from agents.scorer.agent import NeedScorerAgent
from agents.scorer.evidence import normalize_country_code, parse_date
from agents.scorer.live_search import search_company_signals
from agents.scorer.schemas import EvidenceRecord, ScorerLeadInput
from agents.scorer.signals import map_signal_type
from shared import llm, search_health, tickets
from shared.schemas.output_schemas import CompanyProfile
from shared.service import Service, start
from shared.tracing import trace_session, trace_user_id

LLM_LEADS = int(os.environ.get("SCORER_LLM_LEADS", "50"))
SIGNAL_LEADS = int(os.environ.get("SIGNAL_LEADS", "20"))
SIGNAL_LIVE_FALLBACK = os.environ.get("SIGNAL_LIVE_FALLBACK", "0").strip() == "1"
SEARXNG_URL = os.environ.get("JUSOOR_SEARXNG_URL", "http://127.0.0.1:8888")
SIGNAL_RECHECK_DAYS = int(os.environ.get("SIGNAL_RECHECK_DAYS", "30"))
DEFAULT_OUTPUT_LANGUAGE = (
    os.environ.get("DEFAULT_OUTPUT_LANGUAGE", "ar").strip().lower()
    if os.environ.get("DEFAULT_OUTPUT_LANGUAGE", "ar").strip().lower() in ("ar", "en")
    else "ar"
)
KEEP_RUBRICS = 50
_SIGNAL_COUNTRIES = frozenset({"EG", "SA", "AE", "KW", "BH", "QA", "OM", "JO", "MENA"})


def load_signals(conn, company_key):
    return conn.execute(
        """SELECT * FROM analytics.fact_signal
           WHERE company_key = %s
             AND (expires_at IS NULL OR expires_at >= current_date)
           ORDER BY published_date DESC NULLS LAST
           LIMIT 20""",
        (company_key,),
    ).fetchall()


def recently_checked(conn, company_key, days=SIGNAL_RECHECK_DAYS):
    return conn.execute(
        """SELECT 1 FROM analytics.signal_checks
           WHERE company_key = %s AND checked_at > now() - make_interval(days => %s)""",
        (company_key, days),
    ).fetchone() is not None


def save_signals(conn, company_key, country, signals):
    cc = normalize_country_code(country)
    safe_country = cc if cc in _SIGNAL_COUNTRIES else None
    with conn.transaction():
        for sig in signals:
            conn.execute(
                """INSERT INTO analytics.fact_signal
                       (company_key, signal_type, country, evidence, evidence_url, source, published_date, quote, source_kind)
                   VALUES (%s, %s, %s, %s, %s, 'live_search', %s, %s, 'searxng')
                   ON CONFLICT (company_key, signal_type, evidence_url) DO NOTHING""",
                (
                    company_key,
                    sig.signal_type,
                    safe_country,
                    sig.claim,
                    sig.source_url,
                    parse_date(sig.observed_date),
                    (sig.snippet or sig.claim or None),
                ),
            )
        conn.execute(
            """INSERT INTO analytics.signal_checks (company_key, found, checked_at)
               VALUES (%s, %s, now())
               ON CONFLICT (company_key) DO UPDATE SET found = EXCLUDED.found, checked_at = now()""",
            (company_key, len(signals)),
        )


def load(conn, lead_id):
    """(lead with its client's profile, company, pages it came from, buying signals), or Nones when there is nothing to do."""
    lead = conn.execute(
        """SELECT l.*, t.status, t.input, t.user_id, p.profile FROM app.ticket_leads l JOIN app.tickets t USING (ticket_id)
           JOIN app.profiles p USING (profile_id) WHERE l.lead_id = %s""", (lead_id,)).fetchone()
    if lead is None or lead["state"] != "to_score" or not lead["first_batch"] or lead["status"] == "cancelled":
        return None, None, None, None
    company = conn.execute(
        "SELECT c.* FROM core.companies c WHERE c.company_id = %s " + tickets.OPT_OUT_FILTER,
        (lead["company_id"],),
    ).fetchone()
    if company is None:
        return None, None, None, None
    sources = [row["source_url"] for row in conn.execute(
        """SELECT DISTINCT source_url FROM analytics.company_sources
           WHERE company_key = %s AND source_url <> '' LIMIT 10""", (company["company_key"],))]
    signals = load_signals(conn, company["company_key"])
    return lead, company, sources, signals


def scorer_input(
    company,
    sources,
    signals,
    *,
    lead_tier="gold",
    estimated_scale=None,
    promoted_from_silver=False,
    previous_score=None,
    previous_band=None,
):
    fields = ("company_name", "country", "city", "industry", "description", "phone", "email", "website", "domain", "address")
    tier_val = "silver" if lead_tier == "silver_plus" else "golden"
    return ScorerLeadInput(
        company_id=str(company["company_id"]),
        company_size=company["head_count"],
        source_urls=sources,
        tier=tier_val,
        estimated_scale=estimated_scale,
        promoted_from_silver=bool(promoted_from_silver),
        previous_score=previous_score,
        previous_band=previous_band,
        evidence=[EvidenceRecord(
            evidence_id="signal_%d" % signal["signal_id"], signal_type=map_signal_type(signal["signal_type"], signal["evidence"]),
            claim=signal["evidence"][:300], source_url=signal["evidence_url"], snippet=signal["evidence"][:300],
            observed_date=str(signal["published_date"]) if signal["published_date"] else None, source_name=signal["source"],
            trust_weight=0.85) for signal in signals],
        **{name: company[name] or ("" if name == "country" else None) for name in fields})


class Scorer:
    def __init__(self, *, search_fetcher=None, reference_date=None):
        self.agent = NeedScorerAgent()
        self.search_fetcher = search_fetcher
        self.reference_date = reference_date
        self.rubrics = OrderedDict()          # ticket -> task: what a good buyer of this client looks like, made once

    async def rubric(self, ticket_id, client, use_llm):
        if ticket_id not in self.rubrics:
            self.rubrics[ticket_id] = asyncio.create_task(
                self.agent.rubric_builder.build(
                    client,
                    use_llm=use_llm,
                    output_language=DEFAULT_OUTPUT_LANGUAGE,
                )
            )
            if len(self.rubrics) > KEEP_RUBRICS:
                self.rubrics.popitem(last=False)
        task = self.rubrics[ticket_id]
        try:
            return await asyncio.shield(task)
        except Exception:
            if self.rubrics.get(ticket_id) is task:
                self.rubrics.pop(ticket_id, None)
            raise

    async def score(self, lead, company, sources, signals):
        """The scored lead, or None when it must not be shown (the client itself, nothing known about it)."""
        client = CompanyProfile.model_validate(lead["profile"])
        rubric = await self.rubric(lead["ticket_id"], client, llm.available() and LLM_LEADS > 0)
        use_llm = llm.available() and LLM_LEADS > 0        # a client asked for every one of them
        lead_in = scorer_input(
            company,
            sources,
            signals,
            lead_tier=lead.get("lead_tier") or "gold",
            estimated_scale=lead.get("estimated_scale"),
            promoted_from_silver=bool(lead.get("promoted_from_silver")),
            previous_score=lead.get("need_score"),
            previous_band=lead.get("band"),
        )
        ticket_input = lead.get("input") if isinstance(lead.get("input"), dict) else {}
        answer = await self.agent.score(
            client,
            [lead_in],
            use_llm=use_llm,
            rubric=rubric,
            excluded_domains=ticket_input.get("excluded_domains") or None,
            excluded_competitors=ticket_input.get("excluded_competitors") or None,
        )
        return answer.leads[0] if answer.leads else None

    async def handle(self, job, service):
        lead, company, sources, signals = await service.db(load, int(job["key"]))
        if lead is None:
            return None
        with trace_session(f"ticket:{lead['ticket_id']}"), trace_user_id(lead["user_id"]):
            should_live_search = (
                (SIGNAL_LEADS > 0 and lead["rank"] <= SIGNAL_LEADS)
                or (SIGNAL_LEADS == 0 and SIGNAL_LIVE_FALLBACK and not signals)
            )
            if should_live_search and llm.available() and (self.search_fetcher or search_health.ready(SEARXNG_URL)):
                checked = await service.db(recently_checked, company["company_key"], SIGNAL_RECHECK_DAYS)
                if not checked:
                    lead_input = scorer_input(company, sources, [])
                    found, ok = await search_company_signals(
                        lead_input,
                        turn=service.turn,
                        fetcher=self.search_fetcher,
                        max_queries=2,
                        reference_date=self.reference_date,
                    )
                    if ok:
                        await service.db(save_signals, company["company_key"], company["country"], found)
                        signals = await service.db(load_signals, company["company_key"])
            if llm.available() and LLM_LEADS > 0:
                await service.turn("llm:scorer")
            result = await self.score(lead, company, sources, signals)

        def save(conn):
            if result is None:
                conn.execute("UPDATE app.ticket_leads SET state = 'failed' WHERE lead_id = %s", (lead["lead_id"],))
            else:
                conn.execute("""UPDATE app.ticket_leads SET state = 'scored', need_score = %s, band = %s, reasons = %s,
                                       scored_at = now() WHERE lead_id = %s""",
                             (result.need_score, result.band, Jsonb(details(result)), lead["lead_id"]))
                tickets.notify(conn, lead["ticket_id"], lead["lead_id"])      # shown at once (api/live.py)
            tickets.close_if_done(conn, lead["ticket_id"])

        return save


def details(result):
    """What the client sees next to the score; feedback on the lead also keeps the breakdown, to improve the weights."""
    promo = result.xai.promotion
    return {
        "breakdown": result.breakdown.model_dump(),
        "confidence": result.score_confidence,
        "why_now": result.why_now,
        "pitch_angle": result.pitch_angle,
        "reasons": [reason.model_dump(exclude_none=True) for reason in result.reasons[:5]],
        "risks": result.risks,
        "drivers": {"for": result.xai.top_positive_drivers, "against": result.xai.top_negative_drivers},
        "to_improve": [hint.model_dump() for hint in result.xai.counterfactuals],
        "xai_track": promo.xai_track if promo else "gold",
        "lead_tier": promo.lead_tier if promo else "gold",
        "estimated_scale": promo.estimated_scale if promo else None,
        "score_cap": promo.score_cap if promo else 100,
        "promotion": promo.model_dump(exclude_none=True) if promo else None,
    }


def give_up(conn, job, error):
    """One lead that cannot be scored must not keep the client's ticket open."""
    row = conn.execute("UPDATE app.ticket_leads SET state = 'failed' WHERE lead_id = %s RETURNING ticket_id",
                       (int(job["key"]),)).fetchone()
    if row:
        tickets.close_if_done(conn, row["ticket_id"])


def make_service(dsn=None, slots=None, *, search_fetcher=None, reference_date=None):
    scorer = Scorer(search_fetcher=search_fetcher, reference_date=reference_date)
    return Service("scorer", {"score": scorer.handle}, on_failed={"score": give_up},
                   slots=slots or int(os.environ.get("SCORER_SLOTS", "10")), dsn=dsn)


async def main():
    await make_service().run()


if __name__ == "__main__":
    start(main())
