"""Checks every gold company that has no current check.

    python -m agents.checker.run --dry-run [--limit N] [--report FILE.csv]     changes nothing
    python -m agents.checker.run                                               saves (JUSOOR_PG_DSN, OPENROUTER_API_KEY)

Safe to stop and repeat. A company the LLM did not answer for stays unchecked and is tried again by the next run."""

import argparse
import asyncio
import collections
import csv
import logging

from dotenv import load_dotenv

from agents.checker import reviewer, store
from shared import llm
from shared.db.setup import connect

logger = logging.getLogger("jusoor.checker")
PARALLEL = 12


async def run(dsn=None, dry_run=False, limit=None, ids=None, ask=None):
    """[(company, changes or None when the LLM failed)] for what was looked at."""
    conn = await asyncio.to_thread(connect, dsn)
    lock, gate, out = asyncio.Lock(), asyncio.Semaphore(PARALLEL), []
    has_table = conn.execute("SELECT to_regclass('core.quality_changes') AS t").fetchone()["t"]
    rows = conn.execute("SELECT * FROM core.companies WHERE data_level = 'gold' AND (%s::int[] IS NULL OR company_id = ANY(%s)) "
                        "ORDER BY company_id", (ids, ids)).fetchall()
    done, before = {}, collections.defaultdict(dict)
    if has_table:
        done = {r["company_id"]: r["text_hash"] for r in conn.execute(
            "SELECT company_id, text_hash FROM core.quality_checks WHERE version = %s", (reviewer.VERSION,))}
        for r in conn.execute("SELECT * FROM core.quality_changes ORDER BY change_id"):
            before[r["company_id"]][r["field"], r["old_value"]] = (r["action"], r["new_value"])
    todo = [c for c in rows if done.get(c["company_id"]) != store.digest(c)][:limit]

    def save(company, changes):
        with conn.transaction():
            store.save(conn, company, changes)

    async def one(company):
        async with gate:
            try:
                changes = await reviewer.check(company, ask, before.get(company["company_id"]))
            except Exception as error:
                logger.warning("company %s: %r", company["company_id"], error)
                changes = None
        if changes is not None and not dry_run:
            async with lock:
                await asyncio.to_thread(save, company, changes)
        out.append((company, changes))

    try:
        await asyncio.gather(*(one(c) for c in todo))
    finally:
        conn.close()
    return out


def summary(results):
    count = collections.Counter()
    for company, changes in results:
        failed = changes and any(action == "cleared" for _, action, *_ in changes)
        count["no answer" if changes is None else "silver" if failed else "cured" if changes else "ok"] += 1
    return dict(count)


def write_report(path, results):
    with open(path, "w", encoding="utf-8-sig", newline="") as handle:
        out = csv.writer(handle)
        out.writerow(["company_id", "country", "company_name", "field", "action", "old_value", "new_value", "rule", "reason"])
        for company, changes in sorted(results, key=lambda x: x[0]["company_id"]):
            for field, action, value, rule, reason in changes or []:
                out.writerow([company["company_id"], company["country"], company["company_name"], field, action,
                              company[field], value or "", rule, reason])


if __name__ == "__main__":
    load_dotenv()
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(name)s %(message)s")
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--report")
    args = parser.parse_args()
    if not llm.available():
        raise SystemExit("set OPENROUTER_API_KEY")
    results = asyncio.run(run(dry_run=args.dry_run, limit=args.limit))
    if args.report:
        write_report(args.report, results)
    print(("dry run, nothing saved: " if args.dry_run else "saved: ") + str(summary(results)))
