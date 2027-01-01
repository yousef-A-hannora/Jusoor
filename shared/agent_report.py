"""The report of the four 24/7 agents for the admin dashboard: what is up, what each did today, what is stuck, and the
tokens it used. It only reads. "Today" is the UTC day, because the day's money for the models (work.llm_spend) is too."""

from shared import admin
from shared.llm_gateway import CLIENT_SIDE, SPENT, limits

TODAY = "date_trunc('day', now() AT TIME ZONE 'utc') AT TIME ZONE 'utc'"
LATE = "30 minutes"           # a job that waited longer, while its agent finished nothing in that time, is stuck
KINDS = {"enricher": ["enrich"], "signal_collector": ["signal_company", "signal_feed"], "embedder": ["embed"], "collector": []}
NO_TOKENS = {"calls": 0, "tokens_in": 0, "tokens_out": 0, "usd": 0.0}


def _one(conn, sql, args=()):
    return dict(conn.execute(sql, args).fetchone())


def _queue(conn, kinds):
    row = _one(conn, f"""
        SELECT count(*) FILTER (WHERE state = 'queued' AND run_after <= now()) AS waiting,
               count(*) FILTER (WHERE state = 'queued' AND run_after <= now() - interval '{LATE}') AS late,
               count(*) FILTER (WHERE state = 'queued' AND run_after > now() AND error IS NOT NULL) AS put_off,
               count(*) FILTER (WHERE state = 'running' AND coalesce(lease_until, now()) >= now()) AS running,
               count(*) FILTER (WHERE state = 'running' AND lease_until < now()) AS abandoned,
               count(*) FILTER (WHERE state = 'failed' AND finished_at >= {TODAY}) AS failed_today,
               count(*) FILTER (WHERE state = 'done' AND finished_at >= {TODAY}) AS done_today,
               max(finished_at) FILTER (WHERE state = 'done') AS last_done,
               coalesce(max(finished_at) FILTER (WHERE state = 'done') > now() - interval '{LATE}', false) AS moving
        FROM work.jobs WHERE kind = ANY(%s)""", (kinds,))
    late = 0 if row["moving"] else row["late"]            # a long queue that moves is only long
    queue = {"waiting": row["waiting"] - late, "running": row["running"], "stuck": late + row["abandoned"],
             "put_off": row["put_off"], "failed_today": row["failed_today"]}
    return queue, row


def _collector(conn):
    levels = {r["data_level"]: r["n"] for r in conn.execute(
        f"SELECT data_level, count(*) AS n FROM core.companies WHERE first_seen_at >= {TODAY} GROUP BY 1")}
    pages = _one(conn, """SELECT count(*) FILTER (WHERE state = 'queued') AS waiting, count(*) FILTER (WHERE state = 'running') AS running,
                                 count(*) FILTER (WHERE state = 'running' AND claimed_at < now() - interval '30 minutes') AS stuck
                          FROM crawl.frontier WHERE state IN ('queued', 'running')""")
    searches = _one(conn, f"""SELECT count(*) AS n, count(*) FILTER (WHERE results > 0) AS useful, max(ran_at) AS last
                              FROM discovery.queries WHERE ran_at >= {TODAY}""")
    today = {"new_companies": {"total": sum(levels.values()), **{x: levels.get(x, 0) for x in ("gold", "silver", "bronze")}},
             "searches": searches["n"], "useful_searches": searches["useful"]}
    queue = {"waiting": pages["waiting"], "running": pages["running"] - pages["stuck"], "stuck": pages["stuck"],
             "put_off": 0, "failed_today": 0}
    last = _one(conn, "SELECT max(first_seen_at) AS last FROM core.companies WHERE company_id > (SELECT max(company_id) - 100 FROM core.companies)")
    return today, queue, max(filter(None, (last["last"], searches["last"])), default=None), []


def _enricher(conn):
    queue, jobs = _queue(conn, KINDS["enricher"])
    results = {r["result"]: r["n"] for r in conn.execute(
        f"SELECT result, count(*) AS n FROM core.enrichment_state WHERE last_try_at >= {TODAY} GROUP BY 1")}
    known = {name: results.pop(name, 0) for name in ("enriched", "partial", "not_found")}
    gold = _one(conn, f"""SELECT count(DISTINCT company_id) AS n FROM analytics.level_changes
                          WHERE to_level = 'gold' AND from_level IS NOT NULL AND changed_at >= {TODAY}""")["n"]
    other = sum(results.values())
    return {"done": sum(known.values()) + other, **known, "other": other, "became_gold": gold}, queue, jobs["last_done"], []


def _signal_collector(conn):
    queue, jobs = _queue(conn, KINDS["signal_collector"])
    new = _one(conn, f"SELECT count(*) AS n FROM analytics.fact_signal WHERE collected_at >= {TODAY}")["n"]
    checked = _one(conn, f"SELECT count(*) AS n FROM analytics.signal_checks WHERE checked_at >= {TODAY}")["n"]
    feeds = conn.execute("SELECT feed_name, consecutive_failures AS fails, last_error FROM analytics.signal_feed_state WHERE enabled").fetchall()
    stopped = [f for f in feeds if f["fails"] >= 5]       # agents/signal_collector/planner.py MAX_FEED_FAILURES: not read again
    problems = [{"code": "feed_stopped", "detail": f"{f['feed_name']}: {f['last_error'] or ''}"[:160]} for f in stopped]
    return {"new_signals": new, "companies_checked": checked, "feeds_ok": len(feeds) - len(stopped),
            "feeds_stopped": len(stopped)}, queue, jobs["last_done"], problems


def _embedder(conn):
    queue, jobs = _queue(conn, KINDS["embedder"])
    checks = _one(conn, f"""SELECT count(*) AS checked, count(*) FILTER (WHERE result = 'cured') AS cured,
                                   count(*) FILTER (WHERE result = 'failed') AS sent_back
                            FROM core.quality_checks WHERE checked_at >= {TODAY}""")
    return {"done": jobs["done_today"], **checks}, queue, jobs["last_done"], []


READ = {"collector": _collector, "enricher": _enricher, "signal_collector": _signal_collector, "embedder": _embedder}


def _tokens(conn):
    """(each of the four agents, the other users of the models, all together). Names come from the containers: signal-collector."""
    spent = {r["agent"].replace("-", "_"): {"calls": r["calls"], "tokens_in": int(r["tokens_in"]), "tokens_out": int(r["tokens_out"]),
                                            "usd": round(float(r["usd"]), 4)}
             for r in conn.execute("""SELECT agent, sum(calls) AS calls, sum(tokens_in) AS tokens_in, sum(tokens_out) AS tokens_out, sum(usd) AS usd
                                      FROM work.llm_spend WHERE day = (now() AT TIME ZONE 'utc')::date GROUP BY 1 ORDER BY 1""")}
    total = {k: sum(s[k] for s in spent.values()) for k in NO_TOKENS} if spent else dict(NO_TOKENS)
    total["usd"] = round(float(total["usd"]), 4)
    mine = {name: spent.pop(name, dict(NO_TOKENS)) for name in admin.AGENT_NAMES}
    return mine, spent, total


def report(conn):
    enabled = admin.get_agent_control(conn)["enabled"]
    live = admin.active_instances_by_agent(conn)
    notes = {r["agent_name"]: r["problem"] for r in conn.execute("SELECT agent_name, problem FROM work.agent_problems")}
    mine, others, total = _tokens(conn)
    agents = {}
    for name in admin.AGENT_NAMES:
        today, queue, last, problems = READ[name](conn)
        running = [w for w in live[name] if w["state"] == "running"]
        if name in notes:
            problems.insert(0, {"code": "web_search", "detail": notes[name]})
        if queue["stuck"]:
            problems.append({"code": "stuck", "detail": str(queue["stuck"])})
        if queue["failed_today"]:
            problems.append({"code": "failed", "detail": str(queue["failed_today"])})
        status = ("paused" if live[name] or not enabled else "down") if not running else "problem" if problems else "up"
        agents[name] = {"status": status, "instances": len(running), "today": today, "queue": queue, "last_activity": last,
                        "problems": problems, "tokens": mine[name]}
    used = _one(conn, SPENT, (CLIENT_SIDE,))
    data_limit, all_limit = limits()
    return {"agents": agents, "tokens": {"total": total, "others": others},
            "credit": {"data_used": round(used["data"], 4), "data_limit": data_limit,          # USD of all days
                       "all_used": round(used["everybody"], 4), "all_limit": all_limit},
            "day": _one(conn, "SELECT (now() AT TIME ZONE 'utc')::date AS d")["d"]}
