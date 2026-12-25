"""Service `scorer`: one job, one lead. Run as many instances as needed.

    python -m agents.scorer.service      (JUSOOR_PG_DSN; OPENROUTER_API_KEY for the LLM)

The rules score every lead. The LLM reads the first SCORER_LLM_LEADS leads of a ticket (the identifier's order) and the
leads added later: two calls per lead, so the rest of a 1000-lead ticket stays free and fast. 0 = rules only.
"""

import asyncio
import os
from collections import OrderedDict

from psycopg.types.json import Jsonb

from agents.scorer.agent import NeedScorerAgent
from agents.scorer.schemas import EvidenceRecord, ScorerLeadInput
from agents.scorer.signals import map_signal_type
from shared import llm, tickets
from shared.schemas.output_schemas import CompanyProfile
from shared.service import Service, start

LLM_LEADS = int(os.environ.get("SCORER_LLM_LEADS", "50"))
KEEP_RUBRICS = 50


def load(conn, lead_id):
    """(lead with its client's profile, company, pages it came from, buying signals), or Nones when there is nothing to do."""
    lead = conn.execute(
        """SELECT l.*, t.status, p.profile FROM app.ticket_leads l JOIN app.tickets t USING (ticket_id)
           JOIN app.profiles p USING (profile_id) WHERE l.lead_id = %s""", (lead_id,)).fetchone()
    if lead is None or lead["state"] != "to_score" or lead["status"] == "cancelled":
        return None, None, None, None
    company = conn.execute("SELECT * FROM core.companies WHERE company_id = %s", (lead["company_id"],)).fetchone()
    sources = [row["source_url"] for row in conn.execute(
        """SELECT DISTINCT source_url FROM analytics.company_sources
           WHERE company_key = %s AND source_url <> '' LIMIT 10""", (company["company_key"],))]
    signals = conn.execute("SELECT * FROM analytics.fact_signal WHERE company_key = %s ORDER BY published_date DESC LIMIT 20",
                           (company["company_key"],)).fetchall()
    return lead, company, sources, signals


def scorer_input(company, sources, signals):
    fields = ("company_name", "country", "city", "industry", "description", "phone", "email", "website", "domain", "address")
    return ScorerLeadInput(
        company_id=str(company["company_id"]), company_size=company["head_count"], source_urls=sources, tier="golden",
        evidence=[EvidenceRecord(
            evidence_id="signal_%d" % signal["signal_id"], signal_type=map_signal_type(signal["signal_type"], signal["evidence"]),
            claim=signal["evidence"][:300], source_url=signal["evidence_url"], snippet=signal["evidence"][:300],
            observed_date=str(signal["published_date"] or signal["collected_at"].date()), source_name=signal["source"],
            trust_weight=0.85) for signal in signals],
        **{name: company[name] or ("" if name == "country" else None) for name in fields})


class Scorer:
    def __init__(self):
        self.agent = NeedScorerAgent()
        self.rubrics = OrderedDict()          # ticket -> task: what a good buyer of this client looks like, made once

    async def rubric(self, ticket_id, client, use_llm):
        if ticket_id not in self.rubrics:
            self.rubrics[ticket_id] = asyncio.create_task(self.agent.rubric_builder.build(client, use_llm=use_llm))
            if len(self.rubrics) > KEEP_RUBRICS:
                self.rubrics.popitem(last=False)
        return await asyncio.shield(self.rubrics[ticket_id])

    async def score(self, lead, company, sources, signals):
        """The scored lead, or None when it must not be shown (the client itself, nothing known about it)."""
        client = CompanyProfile.model_validate(lead["profile"])
        rubric = await self.rubric(lead["ticket_id"], client, llm.available() and LLM_LEADS > 0)
        use_llm = llm.available() and LLM_LEADS > 0 and (lead["rank"] <= LLM_LEADS or not lead["first_batch"])
        answer = await self.agent.score(client, [scorer_input(company, sources, signals)], use_llm=use_llm, rubric=rubric)
        return answer.leads[0] if answer.leads else None

    async def handle(self, job, service):
        lead, company, sources, signals = await service.db(load, int(job["key"]))
        if lead is None:
            return None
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
            tickets.close_if_done(conn, lead["ticket_id"])

        return save


def details(result):
    """What the client sees next to the score; feedback on the lead also keeps the breakdown, to improve the weights."""
    return {
        "breakdown": result.breakdown.model_dump(),
        "confidence": result.score_confidence,
        "why_now": result.why_now,
        "pitch_angle": result.pitch_angle,
        "reasons": [reason.model_dump(exclude_none=True) for reason in result.reasons[:5]],
        "risks": result.risks,
        "drivers": {"for": result.xai.top_positive_drivers, "against": result.xai.top_negative_drivers},
        "to_improve": [hint.model_dump() for hint in result.xai.counterfactuals],
    }


def give_up(conn, job, error):
    """One lead that cannot be scored must not keep the client's ticket open."""
    row = conn.execute("UPDATE app.ticket_leads SET state = 'failed' WHERE lead_id = %s RETURNING ticket_id",
                       (int(job["key"]),)).fetchone()
    if row:
        tickets.close_if_done(conn, row["ticket_id"])


def make_service(dsn=None, slots=None):
    return Service("scorer", {"score": Scorer().handle}, on_failed={"score": give_up},
                   slots=slots or int(os.environ.get("SCORER_SLOTS", "10")), dsn=dsn)


async def main():
    await make_service().run()


if __name__ == "__main__":
    start(main())
