"""python -m harness.collector init | migrate | discover | run --minutes N | status | sites | blocked [--csv f]
(DSN: JUSOOR_PG_DSN)"""

import argparse
import asyncio
import json
import os
import sys
import time

from harness import config
from harness.collector import db, discovery, migrate, people, pipeline, supervisor


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m harness.collector")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="create the PostgreSQL schema (safe to repeat)")
    m = sub.add_parser("migrate", help="copy the DuckDB warehouse into PostgreSQL once")
    m.add_argument("--duckdb", default=config.WAREHOUSE_PATH)
    d = sub.add_parser("discover", help="one discovery pass (SearXNG, Common Crawl, rule sources)")
    d.add_argument("--queries", type=int, default=20)
    d.add_argument("--seconds", type=int, default=300)
    r = sub.add_parser("run", help="run the collector")
    r.add_argument("--minutes", type=float, default=5)
    r.add_argument("--no-discover", action="store_true")
    r.add_argument("--queries", type=int, default=40, help="search queries per run")
    r.add_argument("--report", help="write the run summary to this JSON file")
    sub.add_parser("status", help="counts from PostgreSQL")
    s = sub.add_parser("sites", help="list sites by status (e.g. directory_candidate, blocked)")
    s.add_argument("--status", default="directory_candidate")
    s.add_argument("--limit", type=int, default=20)
    b = sub.add_parser("blocked", help="sites that blocked us (CAPTCHA, 403, 429 ...); --csv writes them all")
    b.add_argument("--csv", help="write every blocked site to this CSV file")
    b.add_argument("--limit", type=int, default=20)
    rp = sub.add_parser("reprocess-discovery", help="rebuild companies found by search since a time from their raw "
                                                     "pages with the current cleaning rules")
    rp.add_argument("--since", required=True, help="e.g. 2026-12-19 or 2026-12-19T14:00+02:00")
    fp = sub.add_parser("forget-person", help="a decision maker asked to be removed: delete and never store again")
    fp.add_argument("--company-key", required=True, help="core.companies.company_key, e.g. d:example.com|EG")
    fp.add_argument("--name", required=True)
    pp = sub.add_parser("people-from-pages", help="read decision makers again in the saved company pages (no site is visited)")
    pp.add_argument("--save", action="store_true", help="without it: only count")
    args = parser.parse_args(argv)

    conn = db.connect()
    if args.command == "init":
        db.init_schema(conn)
        print("schema ready")
    elif args.command == "forget-person":
        db.init_schema(conn)
        print("rows deleted: " + str(people.forget(conn, args.company_key, args.name)) + " (request saved)")
    elif args.command == "people-from-pages":
        print(json.dumps(pipeline.people_from_saved_pages(conn, args.save), indent=2))
    elif args.command == "migrate":
        db.init_schema(conn)
        started = time.time()
        result = migrate.from_duckdb(conn, args.duckdb)
        result["seconds"] = round(time.time() - started, 1)
        print(json.dumps(result, indent=2))
    elif args.command == "discover":
        db.init_schema(conn)
        print(json.dumps(discovery.run(conn, args.queries, 200, time.time() + args.seconds), indent=2))
    elif args.command == "run":
        db.init_schema(conn)
        before = supervisor.status(conn)
        conn.close()
        started = time.time()
        try:
            stats = asyncio.run(supervisor.Supervisor().run(args.minutes, discover=not args.no_discover,
                                                             queries=args.queries))
        except BaseException as error:                # still write the report and exit (no hang on leftover threads)
            stats = {"run_error": repr(error)[:500]}
        conn = db.connect()
        report = {"minutes": round((time.time() - started) / 60, 2), "stats": stats,
                  "before": before, "after": supervisor.status(conn)}
        text = json.dumps(report, indent=2, ensure_ascii=False, default=str)
        print(text)
        if args.report:
            os.makedirs(os.path.dirname(os.path.abspath(args.report)), exist_ok=True)
            with open(args.report, "w", encoding="utf-8") as handle:
                handle.write(text)
        conn.close()
        sys.stdout.flush()
        # exit 3 = the data budget is full (the loop waits and warns instead of fetching pages it cannot save)
        os._exit(3 if isinstance(stats, dict) and stats.get("budget_full") else 0)
    elif args.command == "sites":
        rows = conn.execute("""SELECT s.domain, s.kind, s.status, s.status_reason, s.origin, s.country, s.category,
                               s.pages_fetched, c.first_url FROM crawl.sites s
                               LEFT JOIN discovery.candidates c ON c.domain = s.domain
                               WHERE s.status = %s ORDER BY s.updated_at DESC LIMIT %s""",
                            (args.status, args.limit)).fetchall()
        print(json.dumps(rows, indent=2, ensure_ascii=False, default=str))
    elif args.command == "blocked":
        summary = conn.execute("""SELECT block_kind, count(*) AS sites FROM meta.blocked_sites
                                  GROUP BY 1 ORDER BY 2 DESC""").fetchall()
        listing = """SELECT b.*, co.company_name AS known_company_name, co.data_level AS known_company_level
                     FROM meta.blocked_sites b
                     LEFT JOIN LATERAL (SELECT company_name, data_level FROM core.companies
                                        WHERE domain = b.domain LIMIT 1) co ON true
                     ORDER BY b.last_blocked_at DESC"""
        if args.csv:
            import csv
            rows = conn.execute(listing).fetchall()
            os.makedirs(os.path.dirname(os.path.abspath(args.csv)), exist_ok=True)
            with open(args.csv, "w", newline="", encoding="utf-8-sig") as handle:
                writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()) if rows else ["domain"])
                writer.writeheader()
                writer.writerows(rows)
            print(json.dumps({"csv": args.csv, "rows": len(rows), "by_kind": summary}, indent=2, default=str))
        else:
            rows = conn.execute(listing + " LIMIT %s", (args.limit,)).fetchall()
            print(json.dumps({"by_kind": summary, "latest": rows}, indent=2, ensure_ascii=False, default=str))
    elif args.command == "reprocess-discovery":
        db.init_schema(conn)
        result = pipeline.reprocess_discovery(conn, args.since, held=pipeline.held_sources())
        print(json.dumps(result, indent=2, default=str))
    elif args.command == "status":
        print(json.dumps(supervisor.status(conn), indent=2, ensure_ascii=False))
    conn.close()


if __name__ == "__main__":
    main()
