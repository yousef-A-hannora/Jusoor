"""Service `odoo`: puts scored leads in each client's own Odoo CRM, and brings back which were won or lost.

    python -m integrations.odoo.service        (JUSOOR_PG_DSN, CRM_SECRET_KEY)

One job is one lead. A lead is looked up in Odoo by its reference before it is created, so a job that runs twice (a worker
that died after Odoo answered) never makes a second one."""

import asyncio
import logging
import os

from integrations.odoo import mapping, store
from integrations.odoo.client import OdooError
from shared import tickets
from shared.service import Later, Service, start

logger = logging.getLogger("jusoor.odoo")
SYNC_SECONDS = int(os.environ.get("ODOO_SYNC_SECONDS", "900"))
TAG = "Jusoor"
OUTCOME_FIELDS = ["active", "probability", "won_status"]


def tag(odoo):
    """The id of the tag 'Jusoor', or None when this user may not make tags: the lead is sent without it."""
    try:
        found = odoo.search_read("crm.tag", [["name", "=", TAG]], ["id"], 1)
        return found[0]["id"] if found else odoo.create("crm.tag", {"name": TAG})
    except OdooError as error:
        if error.retry:
            raise
        return None


def send(odoo, lead):
    """The id of the opportunity in Odoo."""
    found = odoo.search_read("crm.lead", [["referred", "=", mapping.reference(lead["lead_id"])]], ["id"], 1,
                             context={"active_test": False})
    if found:
        return found[0]["id"]
    country = odoo.search_read("res.country", [["code", "=", lead["country"]]], ["id"], 1)
    values = mapping.opportunity(lead, country[0]["id"] if country else None, tag(odoo))
    # Odoo's paid "Lead Enrichment" looks up every new lead with an email, from the client's credits. Ours are complete.
    if odoo.call("crm.lead", "fields_get", allfields=["iap_enrich_done"], attributes=["type"]):
        values["iap_enrich_done"] = True
    return odoo.create("crm.lead", values)


class Sender:
    def __init__(self):
        self.locks = {}         # one lead at a time per client: Odoo Online limits the pace, and tags are made once

    async def handle(self, job, service):
        lead = await service.db(store.load, int(job["key"]))
        if lead is None:
            return None
        async with self.locks.setdefault(lead["user_id"], asyncio.Lock()):
            try:
                odoo = await service.db(store.client, lead["user_id"])
                odoo_id = await asyncio.to_thread(send, odoo, lead)
            except OdooError as error:
                if error.retry:
                    raise Later("odoo: " + str(error), 300) from None
                problem = str(error)
                return lambda conn: refused(conn, lead, problem)
        return lambda conn: store.finished(conn, lead["lead_id"], odoo_id)


def refused(conn, lead, problem):
    store.finished(conn, lead["lead_id"], error=problem)
    conn.execute("UPDATE app.odoo_connections SET error = %s WHERE user_id = %s", (problem[:300], lead["user_id"]))


def give_up(conn, job, error):
    store.finished(conn, int(job["key"]), error=error)


def auto_send(conn):
    """New leads of the clients who asked for it."""
    for row in conn.execute("SELECT user_id, min_score FROM app.odoo_connections WHERE auto_send").fetchall():
        store.queue(conn, row["user_id"], min_score=row["min_score"])


def due(conn):
    return conn.execute(
        """SELECT user_id FROM app.odoo_connections k
           WHERE (synced_at IS NULL OR synced_at < now() - make_interval(secs => %s))
             AND EXISTS (SELECT 1 FROM app.odoo_leads o WHERE o.user_id = k.user_id AND o.url = k.url
                         AND o.state = 'sent' AND o.outcome IS NULL)""", (SYNC_SECONDS,)).fetchall()


def open_leads(conn, user_id):
    return {row["odoo_id"]: row["lead_id"] for row in conn.execute(
        """SELECT o.odoo_id, o.lead_id FROM app.odoo_leads o JOIN app.odoo_connections k ON k.user_id = o.user_id AND k.url = o.url
           WHERE o.user_id = %s AND o.state = 'sent' AND o.outcome IS NULL""", (user_id,))}


def read_outcomes(odoo, ids):
    """{odoo_id: outcome} of the closed ones."""
    if odoo.version is None:
        odoo.connect()
    fields = OUTCOME_FIELDS if odoo.version >= 19 else OUTCOME_FIELDS[:2]       # won_status is new in 19
    out = {}
    for i in range(0, len(ids), 200):
        for record in odoo.search_read("crm.lead", [["id", "in", ids[i:i + 200]]], fields, 200, context={"active_test": False}):
            result = mapping.outcome(record)
            if result:
                out[record["id"]] = result
    return out


def save_outcomes(conn, user_id, leads, found, error=None):
    with conn.transaction():
        for odoo_id, result in found.items():
            if conn.execute("UPDATE app.odoo_leads SET outcome = %s, updated_at = now() WHERE lead_id = %s AND outcome IS NULL",
                            (result, leads[odoo_id])).rowcount:
                tickets.feedback(conn, leads[odoo_id], user_id, result, "from Odoo")       # the scorer learns from it
        conn.execute("UPDATE app.odoo_connections SET synced_at = now(), error = %s WHERE user_id = %s", (error, user_id))


async def sync(service):
    """Reads won and lost from every connected Odoo that is due. One client's problem never stops the others."""
    for row in await service.db(due):
        user_id, leads, found, problem = row["user_id"], {}, {}, None
        try:
            leads = await service.db(open_leads, user_id)
            odoo = await service.db(store.client, user_id)
            found = await asyncio.to_thread(read_outcomes, odoo, list(leads))
        except (OdooError, RuntimeError) as error:
            problem = str(error)[:300]
        await service.db(save_outcomes, user_id, leads, found, problem)


async def keep_syncing(service):
    while not service.stop.is_set():
        try:
            await sync(service)
        except Exception as error:                   # the database is away: next time
            logger.warning("sync: %r", error)
        await asyncio.sleep(30)


def make_service(dsn=None):
    return Service("odoo", {"odoo_send": Sender().handle}, on_failed={"odoo_send": give_up}, every=[(20, auto_send)], slots=5, dsn=dsn)


async def main():
    service = make_service()
    syncing = asyncio.create_task(keep_syncing(service))
    try:
        await service.run()
    finally:
        syncing.cancel()


if __name__ == "__main__":
    start(main())
