"""Service `scorer`: one job, one lead. Run as many instances as needed.

    python -m agents.scorer.service      (JUSOOR_PG_DSN; OPENROUTER_API_KEY, else the identifier's keyword fit is used)
"""

import os

from psycopg.types.json import Jsonb

from agents.scorer import scorer
from shared import llm, tickets
from shared.service import Service, start


def load(conn, lead_id):
    lead = conn.execute(
        """SELECT l.*, t.status, p.profile FROM app.ticket_leads l JOIN app.tickets t USING (ticket_id)
           JOIN app.profiles p USING (profile_id) WHERE l.lead_id = %s""", (lead_id,)).fetchone()
    if lead is None or lead["state"] != "to_score" or lead["status"] == "cancelled":
        return None, None, None
    company = conn.execute("SELECT * FROM core.companies WHERE company_id = %s", (lead["company_id"],)).fetchone()
    sources = [row["source_url"] for row in conn.execute(
        """SELECT DISTINCT source_url FROM analytics.company_sources
           WHERE company_key = %s AND source_url <> '' LIMIT 5""", (company["company_key"],))]
    return lead, company, sources


async def handle(job, service):
    lead, company, sources = await service.db(load, int(job["key"]))
    if lead is None:
        return None
    judged = None
    if llm.available():
        await service.turn("llm:scorer")
        judged = await scorer.judge(lead["profile"], company, os.environ.get("SCORER_MODEL"))
    result = scorer.score(company, sources, lead["fit_score"], judged)

    def save(conn):
        conn.execute("""UPDATE app.ticket_leads SET state = 'scored', need_score = %s, band = %s, reasons = %s,
                               scored_at = now() WHERE lead_id = %s""",
                     (result["need_score"], result["band"], Jsonb(result["reasons"]), lead["lead_id"]))
        tickets.close_if_done(conn, lead["ticket_id"])

    return save


def give_up(conn, job, error):
    """One lead that cannot be scored must not keep the client's ticket open."""
    row = conn.execute("UPDATE app.ticket_leads SET state = 'failed' WHERE lead_id = %s RETURNING ticket_id",
                       (int(job["key"]),)).fetchone()
    if row:
        tickets.close_if_done(conn, row["ticket_id"])


def make_service(dsn=None, slots=None):
    return Service("scorer", {"score": handle}, on_failed={"score": give_up},
                   slots=slots or int(os.environ.get("SCORER_SLOTS", "10")), dsn=dsn)


async def main():
    await make_service().run()


if __name__ == "__main__":
    start(main())
