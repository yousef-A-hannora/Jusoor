"""Priority queue feeder for 24/7 signal-collector (mirrors agents/enricher/planner.py)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

from agents.enricher.backlog import CONSUMER
from shared import admin, mq

BATCH = 200
TRIAL = int(os.environ.get("SIGNALS_TRIAL", "200"))
RECHECK_ACTIVE_DAYS = int(os.environ.get("SIGNAL_RECHECK_DAYS", "30"))
RECHECK_QUIET_DAYS = int(os.environ.get("SIGNAL_RECHECK_QUIET_DAYS", "90"))
MAX_FEED_FAILURES = 5
DEFAULT_FEEDS_PATH = Path(__file__).resolve().parent / "feeds.yaml"


def signals_approved() -> bool:
    return os.environ.get("JUSOOR_SIGNALS_APPROVED", "0").strip() == "1"


def signals_trial_limit() -> int:
    """Read SIGNALS_TRIAL dynamically so runtime/test env overrides take effect immediately."""
    raw = os.environ.get("SIGNALS_TRIAL", "").strip()
    if not raw:
        return TRIAL
    try:
        return max(0, int(raw))
    except ValueError:
        return TRIAL


def load_feeds(path: str | Path | None = None) -> list[dict[str, Any]]:
    target = Path(path or DEFAULT_FEEDS_PATH)
    if not target.exists():
        return []
    raw = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    feeds = raw.get("feeds") if isinstance(raw, dict) else []
    return [f for f in (feeds or []) if isinstance(f, dict) and f.get("name") and f.get("url")]


def sync_feeds(conn, feeds_path: str | Path | None = None) -> list[dict[str, Any]]:
    """Upsert declarative feeds.yaml entries (including `enabled`) into analytics.signal_feed_state."""
    feeds = load_feeds(feeds_path)
    for feed in feeds:
        conn.execute(
            """INSERT INTO analytics.signal_feed_state (feed_name, kind, url, enabled)
               VALUES (%s, %s, %s, %s)
               ON CONFLICT (feed_name) DO UPDATE
                 SET kind = EXCLUDED.kind,
                     url = EXCLUDED.url,
                     enabled = EXCLUDED.enabled""",
            (
                str(feed["name"]),
                str(feed.get("kind") or "rss_news"),
                str(feed["url"]),
                bool(feed.get("enabled", True)),
            ),
        )
    return feeds


def schedule_due_feeds(conn, feeds_path: str | Path | None = None) -> int:
    """Enqueue signal_feed jobs in a single query with exponential failure backoff."""
    ctrl = admin.get_agent_control(conn, use_cache=True)
    if not ctrl["enabled"]:
        return 0
    focus_country = ctrl["target_country"] if ctrl["mode"] == "country_enrichment" else None
    feeds = sync_feeds(conn, feeds_path)
    if focus_country:
        feeds = [
            f for f in feeds
            if not f.get("country") or str(f.get("country")).upper() in (focus_country, "MENA")
        ]
    if not feeds:
        return 0
    names = [str(f["name"]) for f in feeds]
    cadences = [max(15, int(f.get("cadence_minutes") or 60)) for f in feeds]
    rows = conn.execute(
        """SELECT s.feed_name
           FROM analytics.signal_feed_state s
           JOIN unnest(%s::text[], %s::int[]) AS cfg(feed_name, cadence_min)
             ON cfg.feed_name = s.feed_name
           WHERE s.enabled = true
             AND s.consecutive_failures < %s
             AND (
                 s.last_run_at IS NULL
                 OR s.last_run_at <= now() - make_interval(
                     mins => (cfg.cadence_min * power(2, least(greatest(s.consecutive_failures, 0), 4)))::int
                 )
             )
           ORDER BY s.feed_name""",
        (names, cadences, MAX_FEED_FAILURES),
    ).fetchall()
    due = [(row["feed_name"], 0) for row in rows]
    if due:
        mq.put_many(conn, "signal_feed", due, priority=3)
    return len(due)


def _free_clause(recheck_days: int) -> str:
    return (
        f"NOT EXISTS (SELECT 1 FROM analytics.signal_checks sc WHERE sc.company_key = c.company_key "
        f"AND sc.checked_at > now() - make_interval(days => {int(recheck_days)})) "
        f"AND NOT EXISTS (SELECT 1 FROM work.jobs j WHERE j.kind = 'signal_company' "
        f"AND j.key = c.company_id::text AND j.state IN ('queued', 'running'))"
    )


def _watched_ticket_leads(conn, limit: int, *, focus_where: str = "", focus_params: dict | None = None) -> list[int]:
    if conn.execute("SELECT to_regclass('app.tickets') AS t").fetchone()["t"] is None:
        return []
    extra = f"AND {focus_where}" if focus_where else ""
    rows = conn.execute(
        f"""SELECT c.company_id
            FROM app.ticket_leads l
            JOIN app.tickets t USING (ticket_id)
            JOIN core.companies c USING (company_id)
            WHERE t.status IN ('scoring', 'done')
              AND t.watch_until > now()
              AND l.rank <= 50
              AND {_free_clause(RECHECK_ACTIVE_DAYS)}
              {extra}
            GROUP BY c.company_id
            ORDER BY MIN(l.rank), c.company_id
            LIMIT %(limit)s""",
        {"limit": limit, **(focus_params or {})},
    ).fetchall()
    return [row["company_id"] for row in rows]


def _b2b_gold(
    conn,
    limit: int,
    recheck_days: int,
    *,
    only_never_checked: bool = False,
    focus_where: str = "",
    focus_params: dict | None = None,
) -> list[int]:
    extra = (
        "AND NOT EXISTS (SELECT 1 FROM analytics.signal_checks sc WHERE sc.company_key = c.company_key)"
        if only_never_checked
        else ""
    )
    if focus_where:
        extra += f" AND {focus_where}"
    rows = conn.execute(
        f"""SELECT c.company_id
            FROM core.companies c
            WHERE c.data_level = 'gold'
              AND coalesce(c.industry, '') !~* %(consumer)s
              AND {_free_clause(recheck_days)}
              {extra}
            ORDER BY c.company_id
            LIMIT %(limit)s""",
        {"consumer": CONSUMER, "limit": limit, **(focus_params or {})},
    ).fetchall()
    return [row["company_id"] for row in rows]


def top_up(conn) -> int:
    """Enqueue signal_company jobs by priority: watched leads -> new B2B gold -> rotating refresh."""
    ctrl = admin.get_agent_control(conn, use_cache=True)
    if not ctrl["enabled"]:
        return 0
    focus_where, focus_params = admin.scope_sql_filter(
        ctrl["mode"], ctrl["target_country"], ctrl["target_category"], alias="c"
    )
    waiting = conn.execute(
        "SELECT count(*) AS n FROM work.jobs WHERE kind = 'signal_company' AND state IN ('queued', 'running')"
    ).fetchone()["n"]
    if waiting >= BATCH // 4:
        return 0
    room = BATCH - waiting
    if not signals_approved():
        trial_limit = signals_trial_limit()
        checked = conn.execute("SELECT count(*) AS n FROM analytics.signal_checks").fetchone()["n"]
        room = min(room, max(0, trial_limit - checked - waiting))
    if room <= 0:
        return 0

    added = 0
    chosen: set[int] = set()
    for priority, fetch_fn in (
        (1, lambda n: _watched_ticket_leads(conn, n, focus_where=focus_where, focus_params=focus_params)),
        (2, lambda n: _b2b_gold(conn, n, RECHECK_ACTIVE_DAYS, only_never_checked=True, focus_where=focus_where, focus_params=focus_params)),
        (3, lambda n: _b2b_gold(conn, n, RECHECK_QUIET_DAYS, only_never_checked=False, focus_where=focus_where, focus_params=focus_params)),
    ):
        if added >= room:
            break
        ids = [cid for cid in fetch_fn(room - added) if cid not in chosen]
        if ids:
            chosen.update(ids)
            mq.put_many(conn, "signal_company", [(cid, 0) for cid in ids], priority=priority)
            added += len(ids)
    return added
