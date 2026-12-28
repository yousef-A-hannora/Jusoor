"""Connections and sent leads in the database. Every function takes a connection."""

from integrations.odoo import secret
from integrations.odoo.client import Odoo
from shared import mq

SHOWN = "url, database, login, version, auto_send, min_score, error, created_at, synced_at"      # never the key


def save(conn, user_id, odoo, auto_send, min_score):
    conn.execute(
        """INSERT INTO app.odoo_connections (user_id, url, database, login, secret, version, auto_send, min_score)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (user_id) DO UPDATE SET url = EXCLUDED.url, database = EXCLUDED.database, login = EXCLUDED.login,
               secret = EXCLUDED.secret, version = EXCLUDED.version, auto_send = EXCLUDED.auto_send,
               min_score = EXCLUDED.min_score, error = NULL""",
        (user_id, odoo.url, odoo.database, odoo.login, secret.lock(odoo.key), odoo.version, auto_send, min_score))


def show(conn, user_id):
    row = conn.execute("SELECT " + SHOWN + " FROM app.odoo_connections WHERE user_id = %s", (user_id,)).fetchone()
    if row:
        row["leads"] = conn.execute(
            """SELECT count(*) FILTER (WHERE state = 'queued') AS queued, count(*) FILTER (WHERE state = 'sent') AS sent,
                      count(*) FILTER (WHERE state = 'failed') AS failed, count(*) FILTER (WHERE outcome = 'deal') AS won,
                      count(*) FILTER (WHERE outcome = 'not_interested') AS lost
               FROM app.odoo_leads WHERE user_id = %s AND url = %s""", (user_id, row["url"])).fetchone()
    return row


def settings(conn, user_id, auto_send, min_score):
    return conn.execute("UPDATE app.odoo_connections SET auto_send = %s, min_score = %s WHERE user_id = %s",
                        (auto_send, min_score, user_id)).rowcount == 1


def forget(conn, user_id):
    """Deletes the key and stops what is waiting. Leads already in Odoo stay there: they are the client's."""
    with conn.transaction():
        conn.execute("""DELETE FROM work.jobs WHERE kind = 'odoo_send' AND state = 'queued' AND key IN (
                            SELECT lead_id::text FROM app.odoo_leads WHERE user_id = %s)""", (user_id,))
        conn.execute("DELETE FROM app.odoo_leads WHERE user_id = %s AND state <> 'sent'", (user_id,))
        return conn.execute("DELETE FROM app.odoo_connections WHERE user_id = %s", (user_id,)).rowcount == 1


def client(conn, user_id):
    row = conn.execute("SELECT * FROM app.odoo_connections WHERE user_id = %s", (user_id,)).fetchone()
    if row is None:
        return None
    return Odoo(row["url"], row["database"], row["login"], secret.unlock(row["secret"]))


def queue(conn, user_id, ticket_id=None, lead_ids=None, min_score=0):
    """Puts the client's scored leads in the queue: once each, and once per company even when two tickets found it.
    A lead that failed is tried again. Returns how many were added."""
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(7312, hashtext(%s))", (str(user_id),))    # a click and auto_send together
        rows = conn.execute(
            """INSERT INTO app.odoo_leads AS o (lead_id, user_id, company_id, url)
               SELECT DISTINCT ON (l.company_id) l.lead_id, t.user_id, l.company_id, k.url
               FROM app.ticket_leads l JOIN app.tickets t USING (ticket_id) JOIN app.odoo_connections k ON k.user_id = t.user_id
               WHERE t.user_id = %(user)s AND l.state = 'scored' AND l.need_score >= %(score)s
                 AND (%(ticket)s::uuid IS NULL OR t.ticket_id = %(ticket)s) AND (%(ids)s::bigint[] IS NULL OR l.lead_id = ANY(%(ids)s))
                 AND NOT EXISTS (SELECT 1 FROM app.odoo_leads x WHERE x.user_id = t.user_id AND x.company_id = l.company_id
                                 AND x.url = k.url AND x.state <> 'failed')
               ORDER BY l.company_id, l.need_score DESC
               ON CONFLICT (lead_id) DO UPDATE SET state = 'queued', url = EXCLUDED.url, error = NULL, updated_at = now(),
                   odoo_id = CASE WHEN o.url = EXCLUDED.url THEN o.odoo_id END, outcome = NULL
               RETURNING lead_id""",
            {"user": user_id, "score": min_score, "ticket": ticket_id, "ids": lead_ids}).fetchall()
        mq.put_many(conn, "odoo_send", [(row["lead_id"], 0) for row in rows], priority=3)
    return len(rows)


def load(conn, lead_id):
    """The lead as Odoo needs it, or None when there is nothing to send any more."""
    return conn.execute(
        """SELECT o.user_id, l.lead_id, l.need_score, l.band, l.reasons, c.company_name, c.country, c.city, c.industry, c.description,
                  c.phone, c.email, c.website, c.address,
                  (SELECT coalesce(jsonb_agg(DISTINCT s.source_url), '[]') FROM analytics.company_sources s
                   WHERE s.company_key = c.company_key AND s.source_url <> '') AS source_urls,
                  (SELECT coalesce(jsonb_agg(jsonb_build_object('full_name', d.full_name, 'job_title', d.job_title,
                          'email', d.email, 'phone', d.phone)), '[]')
                   FROM core.decision_makers d WHERE d.company_key = c.company_key) AS decision_makers
           FROM app.odoo_leads o JOIN app.ticket_leads l USING (lead_id) JOIN core.companies c ON c.company_id = l.company_id
           JOIN app.odoo_connections k ON k.user_id = o.user_id AND k.url = o.url
           WHERE o.lead_id = %s AND o.state = 'queued' AND l.state = 'scored'""", (lead_id,)).fetchone()


def finished(conn, lead_id, odoo_id=None, error=None):
    conn.execute("UPDATE app.odoo_leads SET state = %s, odoo_id = %s, error = %s, updated_at = now() WHERE lead_id = %s",
                 ("failed" if error else "sent", odoo_id, error and str(error)[:300], lead_id))
