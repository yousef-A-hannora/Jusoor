"""How often something may be tried. Counted in PostgreSQL: the same for every web process, and a restart does not empty it."""


def wait(conn, key, limit, seconds):
    """Seconds until `key` may try again, or 0 when it may now."""
    row = conn.execute(
        """SELECT count(*) AS n, extract(epoch FROM min(at) + make_interval(secs => %s) - now()) AS wait
           FROM work.rate_hits WHERE key = %s AND at > now() - make_interval(secs => %s)""", (seconds, key, seconds)).fetchone()
    return max(1, int(row["wait"])) if row["n"] >= limit else 0


def hit(conn, key, keep_seconds=3600):
    conn.execute("DELETE FROM work.rate_hits WHERE at < now() - make_interval(secs => %s)", (keep_seconds,))
    conn.execute("INSERT INTO work.rate_hits (key) VALUES (%s)", (key,))


def take(conn, key, limit, seconds):
    """Count one try. Seconds to wait when there were too many (then it is not counted), else 0."""
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(7313, hashtext(%s))", (key,))        # two tries at once are counted one by one
        waiting = wait(conn, key, limit, seconds)
        if not waiting:
            hit(conn, key)
    return waiting
