"""Tickets in the database: opened by the API, moved forward by the services. Every function takes a connection."""

import os

from psycopg.types.json import Jsonb

from shared import mq

WATCH_DAYS = 90        # how long new gold companies are added to a finished ticket
TARGET_LEADS = 100     # companies the identifier finds for a ticket
WORTH_SENDING = 30     # to a CRM: in the live runs of 2026-12-28, competitors and companies of another kind were below it


class TicketError(ValueError):
    """Not possible in the ticket's present state."""


# ---------- the client's side ----------
def create(conn, user_id, company_input, target_leads=TARGET_LEADS):
    with conn.transaction():
        ticket = conn.execute(
            "INSERT INTO app.tickets (user_id, input, target_leads) VALUES (%s, %s, %s) RETURNING ticket_id",
            (user_id, Jsonb(company_input.model_dump(mode="json")), target_leads)).fetchone()
        mq.put(conn, "profile", ticket["ticket_id"], priority=1)
    return ticket["ticket_id"]


def get(conn, ticket_id, user_id):
    """The ticket as its owner sees it; None when it does not exist or belongs to someone else."""
    ticket = conn.execute(
        """SELECT t.ticket_id, t.status, t.target_leads, t.error, t.created_at, t.finished_at, t.watch_until,
                  t.session, p.profile
           FROM app.tickets t LEFT JOIN app.profiles p USING (profile_id)
           WHERE t.ticket_id = %s AND t.user_id = %s""", (ticket_id, user_id)).fetchone()
    if ticket is None:
        return None
    session = ticket.pop("session") or {}
    ticket["questions"] = session.get("questions", []) if ticket["status"] == "needs_input" else []
    ticket["leads"] = conn.execute(
        """SELECT count(*) AS total, count(*) FILTER (WHERE state = 'scored') AS scored,
                  count(*) FILTER (WHERE state = 'failed') AS failed,
                  count(*) FILTER (WHERE state = 'to_score') AS waiting,
                  count(*) FILTER (WHERE NOT first_batch) AS added_later
           FROM app.ticket_leads WHERE ticket_id = %s""", (ticket_id,)).fetchone()
    return ticket


def answer(conn, ticket_id, user_id, answers):
    """The client's answers to the profiler's questions: the profiler goes on."""
    with conn.transaction():
        ticket = conn.execute("SELECT status, session FROM app.tickets WHERE ticket_id = %s AND user_id = %s FOR UPDATE",
                              (ticket_id, user_id)).fetchone()
        if ticket is None:
            return False
        if ticket["status"] != "needs_input":
            raise TicketError("this ticket is not waiting for answers")
        asked = {question["field"] for question in ticket["session"]["questions"]}
        given = {field: value for field, value in answers.items() if field in asked and value.strip()}
        if not given:
            raise TicketError("answer at least one of: " + ", ".join(sorted(asked)))
        conn.execute("UPDATE app.tickets SET status = 'queued', session = %s WHERE ticket_id = %s",
                     (Jsonb({**ticket["session"], "answers": given}), ticket_id))
        mq.put(conn, "profile", ticket_id, priority=1)
    return True


def cancel(conn, ticket_id, user_id):
    with conn.transaction():
        row = conn.execute("""UPDATE app.tickets SET status = 'cancelled', finished_at = now(), watch_until = NULL
                              WHERE ticket_id = %s AND user_id = %s AND status <> 'cancelled' RETURNING ticket_id""",
                           (ticket_id, user_id)).fetchone()
        if row is None:
            return False
        conn.execute("""DELETE FROM work.jobs WHERE state = 'queued' AND (
                            (kind IN ('profile', 'match') AND key = %s)
                            OR (kind = 'score' AND key IN (SELECT lead_id::text FROM app.ticket_leads
                                                           WHERE ticket_id = %s)))""", (str(ticket_id), ticket_id))
    return True


def leads(conn, ticket_id, user_id, only_new=False, limit=100, offset=0):
    """Scored leads, best first. Company data and decision makers are read live, never copied into the ticket, so a
    correction or a person's removal shows at once."""
    return conn.execute(
        """SELECT l.lead_id, l.rank, l.need_score, l.band, l.reasons, l.explanation, NOT l.first_batch AS added_later,
                  l.scored_at, c.company_name, c.country, c.city, c.industry, c.description, c.phone, c.email,
                  c.website, c.address,
                  (SELECT coalesce(jsonb_agg(DISTINCT s.source_url), '[]') FROM analytics.company_sources s
                   WHERE s.company_key = c.company_key AND s.source_url <> '') AS source_urls,
                  (SELECT coalesce(jsonb_agg(jsonb_build_object('full_name', d.full_name, 'job_title', d.job_title,
                          'email', d.email, 'phone', d.phone, 'source_url', d.source_url)), '[]')
                   FROM core.decision_makers d WHERE d.company_key = c.company_key) AS decision_makers,
                  (SELECT jsonb_build_object('state', o.state, 'outcome', o.outcome, 'error', o.error)
                   FROM app.odoo_leads o JOIN app.odoo_connections k ON k.user_id = o.user_id AND k.url = o.url
                   WHERE o.user_id = t.user_id AND o.company_id = l.company_id
                   ORDER BY o.state = 'sent' DESC, o.state = 'queued' DESC LIMIT 1) AS odoo
           FROM app.ticket_leads l JOIN app.tickets t USING (ticket_id) JOIN core.companies c USING (company_id)
           WHERE l.ticket_id = %s AND t.user_id = %s AND l.state = 'scored' AND (NOT %s OR NOT l.first_batch)
           ORDER BY l.need_score DESC, l.rank LIMIT %s OFFSET %s""",
        (ticket_id, user_id, only_new, limit, offset)).fetchall()


def latest(conn, user_id):
    """The user's newest ticket that was not cancelled, or None."""
    row = conn.execute("""SELECT ticket_id FROM app.tickets WHERE user_id = %s AND status <> 'cancelled'
                          ORDER BY created_at DESC LIMIT 1""", (user_id,)).fetchone()
    return row and get(conn, row["ticket_id"], user_id)


def matches(conn, ticket_id, user_id, limit=100, offset=0):
    """The identifier's companies in its own order, before any scoring."""
    return conn.execute(
        """SELECT l.rank, l.fit_score, c.company_name, c.country, c.city, c.industry, c.description, c.phone, c.email,
                  c.website
           FROM app.ticket_leads l JOIN app.tickets t USING (ticket_id) JOIN core.companies c USING (company_id)
           WHERE l.ticket_id = %s AND t.user_id = %s ORDER BY l.rank LIMIT %s OFFSET %s""",
        (ticket_id, user_id, limit, offset)).fetchall()


def match_summary(conn, ticket_id, user_id):
    """How many matches per country and for the ten largest industries."""
    out = {}
    for name in ("country", "industry"):
        out[name] = conn.execute(
            "SELECT c." + name + """ AS name, count(*) AS total
               FROM app.ticket_leads l JOIN app.tickets t USING (ticket_id) JOIN core.companies c USING (company_id)
               WHERE l.ticket_id = %s AND t.user_id = %s GROUP BY 1 ORDER BY 2 DESC LIMIT 10""",
            (ticket_id, user_id)).fetchall()
    return out


def feedback(conn, lead_id, user_id, outcome, note=None):
    """Saved for the client, and with the score's breakdown for the scorer's weights (agents/scorer/feedback.py)."""
    with conn.transaction():
        saved = conn.execute(
            """INSERT INTO app.lead_feedback (lead_id, outcome, note)
               SELECT l.lead_id, %s, %s FROM app.ticket_leads l JOIN app.tickets t USING (ticket_id)
               WHERE l.lead_id = %s AND t.user_id = %s""", (outcome, note, lead_id, user_id)).rowcount == 1
        if saved:
            conn.execute(
                """INSERT INTO analytics.scorer_outcomes (company_key, sector, outcome, feature_vector)
                   SELECT c.company_key, coalesce(p.profile->>'primary_domain', 'general'), %s, l.reasons->'breakdown'
                   FROM app.ticket_leads l JOIN core.companies c USING (company_id) JOIN app.tickets t USING (ticket_id)
                   JOIN app.profiles p USING (profile_id)
                   WHERE l.lead_id = %s AND l.reasons->'breakdown' IS NOT NULL""", (outcome, lead_id))
    return saved


# ---------- the services' side (called inside the transaction that finishes a job) ----------
def advance(conn, ticket_id, status, *from_statuses):
    """False when the ticket is somewhere else now (cancelled): the caller then saves nothing."""
    return conn.execute("UPDATE app.tickets SET status = %s WHERE ticket_id = %s AND status = ANY(%s)",
                        (status, ticket_id, list(from_statuses))).rowcount == 1


def fail(conn, ticket_id, error):
    conn.execute("""UPDATE app.tickets SET status = 'failed', error = %s, finished_at = now()
                    WHERE ticket_id = %s AND status NOT IN ('done', 'cancelled')""", (str(error)[:500], ticket_id))


def add_leads(conn, ticket_id, rows, first_batch):
    """rows: [(company_id, rank, fit_score, explanation)]; returns how many are new. Puts one score job per lead: of the
    first batch only the best SCORE_LEADS (default 50), the rest stay 'matched' and are shown without a score."""
    to_score = int(os.environ.get("SCORE_LEADS") or 50)
    added, jobs = 0, []
    for company_id, rank, fit_score, explanation in rows:
        state = "to_score" if rank <= to_score or not first_batch else "matched"
        row = conn.execute(
            """INSERT INTO app.ticket_leads (ticket_id, company_id, rank, fit_score, explanation, first_batch, state)
               VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT (ticket_id, company_id) DO NOTHING RETURNING lead_id""",
            (ticket_id, company_id, rank, fit_score, explanation, first_batch, state)).fetchone()
        if row:
            added += 1
            if state == "to_score":
                jobs.append((row["lead_id"], rank))
    # a client who is waiting comes before leads added to a finished ticket
    mq.put_many(conn, "score", jobs, priority=2 if first_batch else 4)
    return added


def close_if_done(conn, ticket_id):
    """'done' once every lead of the first batch has its final state. The row lock makes two scorers that finish the
    last two leads at the same moment go one after the other, so one of them sees the end."""
    ticket = conn.execute("SELECT status FROM app.tickets WHERE ticket_id = %s FOR UPDATE", (ticket_id,)).fetchone()
    if ticket is None or ticket["status"] != "scoring":
        return False
    return conn.execute(
        """UPDATE app.tickets SET status = 'done', finished_at = now()
           WHERE ticket_id = %s AND NOT EXISTS (SELECT 1 FROM app.ticket_leads
                                                WHERE ticket_id = %s AND first_batch AND state = 'to_score')""",
        (ticket_id, ticket_id)).rowcount == 1
