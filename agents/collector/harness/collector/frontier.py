"""Per-site queue in PostgreSQL. Politeness is enforced here: a claim moves the site's next_allowed_at forward
by its delay in the same transaction, so any number of workers never hit one site faster than its delay."""

import math
import re
import json
from urllib.parse import urlparse

from harness import config

CRAWLABLE = ("active", "trial", "approved")


def domain_of(url):
    raw = str(url or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "https://" + raw
    host = (urlparse(raw).hostname or "").lower().rstrip(".")
    return host.removeprefix("www.")


def add_site(conn, domain, kind, status, origin, country=None, category=None, source_id=None):
    """Returns site_id (existing site: unchanged, its id is returned)."""
    row = conn.execute(
        """INSERT INTO crawl.sites (domain, kind, status, origin, country, category, source_id, delay_seconds)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (domain) DO UPDATE SET domain = EXCLUDED.domain RETURNING site_id""",
        (domain, kind, status, origin, country, category, source_id, config.DELAY_SECONDS)).fetchone()
    return row["site_id"]


def enqueue(conn, site_id, url, kind, depth=0, meta=None):
    """False when the URL is already known."""
    row = conn.execute(
        """INSERT INTO crawl.frontier (site_id, url, kind, depth, meta) VALUES (%s, %s, %s, %s, %s)
           ON CONFLICT (url) DO NOTHING RETURNING item_id""",
        (site_id, url, kind, depth, json.dumps(meta, ensure_ascii=False) if meta is not None else None)).fetchone()
    return row is not None


def claim(conn, browser):
    """The next URL from a site whose delay has passed, or None. browser: take only sites that need a browser."""
    with conn.transaction():
        site = conn.execute(
            """SELECT s.* FROM crawl.sites s
               WHERE s.status = ANY(%s) AND s.needs_browser = %s AND s.next_allowed_at <= now()
                 AND EXISTS (SELECT 1 FROM crawl.frontier f WHERE f.site_id = s.site_id AND f.state = 'queued')
               ORDER BY s.next_allowed_at LIMIT 1 FOR UPDATE SKIP LOCKED""",
            (list(CRAWLABLE), browser)).fetchone()
        if site is None:
            return None
        item = conn.execute(
            """SELECT * FROM crawl.frontier WHERE site_id = %s AND state = 'queued'
               ORDER BY depth, item_id LIMIT 1 FOR UPDATE SKIP LOCKED""", (site["site_id"],)).fetchone()
        if item is None:
            return None
        conn.execute("UPDATE crawl.frontier SET state = 'running', attempts = attempts + 1, claimed_at = now() "
                     "WHERE item_id = %s", (item["item_id"],))
        conn.execute("""UPDATE crawl.sites SET next_allowed_at = now() + make_interval(secs => delay_seconds),
                        pages_fetched = pages_fetched + 1, updated_at = now() WHERE site_id = %s""",
                     (site["site_id"],))
    item = dict(item)
    item["site"] = dict(site)
    return item


def finish(conn, item_id, state, error=None):
    conn.execute("UPDATE crawl.frontier SET state = %s, error = %s WHERE item_id = %s",
                 (state, (error or None) and str(error)[:500], item_id))


def requeue(conn, item_id):
    conn.execute("UPDATE crawl.frontier SET state = 'queued' WHERE item_id = %s", (item_id,))


def set_site(conn, site_id, status, reason=None):
    conn.execute("UPDATE crawl.sites SET status = %s, status_reason = %s, updated_at = now() WHERE site_id = %s",
                 (status, (reason or None) and str(reason)[:500], site_id))


def block_site(conn, site_id, reason, kind=None, url=None, http_status=None):
    """Blocked: stop the site, skip its queue, and record it in meta.blocked_sites (a person may look at it later).
    We never retry with another identity. kind: captcha_challenge / forbidden / rate_limited / ..."""
    if not kind:
        match = re.search(r"status (\d+)", reason or "")
        http_status = http_status or (int(match.group(1)) if match else None)
        kind = {401: "login_required", 403: "forbidden", 429: "rate_limited",
                503: "unavailable_or_challenge"}.get(http_status, "captcha_challenge")
    with conn.transaction():
        set_site(conn, site_id, "blocked", reason)
        conn.execute("""UPDATE crawl.sites SET block_kind = %s, blocked_url = %s, http_status = %s, blocked_at = now()
                        WHERE site_id = %s""", (kind, url, http_status, site_id))
        conn.execute("UPDATE crawl.frontier SET state = 'skipped', error = 'site blocked' "
                     "WHERE site_id = %s AND state = 'queued'", (site_id,))
        conn.execute("""INSERT INTO meta.blocked_sites (domain, site_id, website, block_kind, http_status, blocked_url,
                                                        found_url, origin, site_kind, country, category, reason)
                        SELECT s.domain, s.site_id, 'https://' || s.domain, %s, %s, %s, c.first_url, s.origin, s.kind,
                               s.country, s.category, %s
                        FROM crawl.sites s LEFT JOIN discovery.candidates c ON c.domain = s.domain
                        WHERE s.site_id = %s
                        ON CONFLICT (domain) DO UPDATE SET block_kind = EXCLUDED.block_kind,
                            http_status = EXCLUDED.http_status, blocked_url = EXCLUDED.blocked_url,
                            reason = EXCLUDED.reason, last_blocked_at = now(),
                            times_blocked = meta.blocked_sites.times_blocked + 1""",
                     (kind, http_status, url, (reason or "")[:500], site_id))


def set_needs_browser(conn, site_id):
    conn.execute("UPDATE crawl.sites SET needs_browser = true, updated_at = now() WHERE site_id = %s", (site_id,))


def set_delay(conn, site_id, seconds):
    try:
        val = float(seconds)
    except (TypeError, ValueError):
        return
    if not math.isfinite(val) or val < 0:
        return
    val = min(val, 60.0)
    conn.execute("UPDATE crawl.sites SET delay_seconds = greatest(%s, %s) WHERE site_id = %s",
                 (config.DELAY_SECONDS, val, site_id))


def ready_count(conn, browser):
    """Sites with queued work (whatever their wait): more workers than this cannot help."""
    return conn.execute(
        """SELECT count(*) AS n FROM crawl.sites s WHERE s.status = ANY(%s) AND s.needs_browser = %s
           AND EXISTS (SELECT 1 FROM crawl.frontier f WHERE f.site_id = s.site_id AND f.state = 'queued')""",
        (list(CRAWLABLE), browser)).fetchone()["n"]


def reset_running(conn):
    """Items left 'running' by a stopped process go back to the queue."""
    return conn.execute("UPDATE crawl.frontier SET state = 'queued' WHERE state = 'running'").rowcount
