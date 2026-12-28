"""The message queue between the agents: the table work.jobs in Postgres.

A message is a kind and an ID; the data stays in its own table. An agent saves its result and puts the next job in
the same transaction, so a result without its next step (or the opposite) cannot exist.

    put()     add a job; one open job per (kind, key), a second put only raises its priority
    claim()   take the next job; FOR UPDATE SKIP LOCKED gives every instance a different one
    extend()  still working: keep the lease
    finish()  done; False when the lease was lost and another worker has the job (then save nothing)
    retry()   it failed: again later, or 'failed' after MAX_ATTEMPTS
    defer()   not now (a daily cap is used up): later, without counting an attempt
    reap()    jobs whose last worker died on the last attempt
    turn()    the shared pace of an outside service (work.limits)
"""

MAX_ATTEMPTS = 3
LEASE = "10 minutes"


def put(conn, kind, key, priority=5, rank=0):
    put_many(conn, kind, [(key, rank)], priority)


def put_many(conn, kind, keys, priority=5, wait_days=0):
    """keys: [(key, rank)]. wait_days: not before the start of that day from now (UTC)."""
    with conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO work.jobs (kind, key, rank, priority, run_after)
               VALUES (%s, %s, %s, %s, CASE WHEN %s > 0 THEN date_trunc('day', now()) + make_interval(days => %s) ELSE now() END)
               ON CONFLICT (kind, key) WHERE state IN ('queued', 'running')
               DO UPDATE SET priority = least(work.jobs.priority, EXCLUDED.priority)""",
            [(kind, str(key), rank, priority, wait_days, wait_days) for key, rank in keys])


def claim(conn, kinds, worker):
    return conn.execute(
        """UPDATE work.jobs SET state = 'running', attempts = attempts + 1, worker = %s,
                  lease_until = now() + %s::interval
           WHERE job_id = (
               SELECT job_id FROM work.jobs
               WHERE kind = ANY(%s) AND attempts < %s AND run_after <= now()
                 AND (state = 'queued' OR (state = 'running' AND lease_until < now()))
               ORDER BY priority, rank, job_id
               LIMIT 1 FOR UPDATE SKIP LOCKED)
           RETURNING *""", (worker, LEASE, list(kinds), MAX_ATTEMPTS)).fetchone()


MINE = " WHERE job_id = %s AND state = 'running' AND worker = %s AND attempts = %s"


def _mine(job):
    return (job["job_id"], job["worker"], job["attempts"])


def extend(conn, job):
    return conn.execute("UPDATE work.jobs SET lease_until = now() + %s::interval" + MINE,
                        (LEASE, *_mine(job))).rowcount == 1


def finish(conn, job):
    return conn.execute("UPDATE work.jobs SET state = 'done', finished_at = now(), error = NULL" + MINE,
                        _mine(job)).rowcount == 1


def retry(conn, job, error):
    """The job's new state: 'queued', 'failed', or None when the lease was lost."""
    state = "failed" if job["attempts"] >= MAX_ATTEMPTS else "queued"
    done = conn.execute(
        """UPDATE work.jobs SET state = %s, error = %s, run_after = now() + make_interval(secs => %s),
                  finished_at = CASE WHEN %s = 'failed' THEN now() END""" + MINE,
        (state, str(error)[:500], 30 * job["attempts"], state, *_mine(job))).rowcount
    return state if done else None


def defer(conn, job, seconds, reason):
    return conn.execute(
        """UPDATE work.jobs SET state = 'queued', attempts = attempts - 1, error = %s,
                  run_after = now() + make_interval(secs => %s)""" + MINE,
        (reason, seconds, *_mine(job))).rowcount == 1


def reap(conn, kinds):
    return conn.execute(
        """UPDATE work.jobs SET state = 'failed', finished_at = now(), error = 'worker stopped on the last attempt'
           WHERE kind = ANY(%s) AND state = 'running' AND lease_until < now() AND attempts >= %s RETURNING *""",
        (list(kinds), MAX_ATTEMPTS)).fetchall()


def purge(conn, days=7):
    """Finished jobs are only useful for a while."""
    return conn.execute("DELETE FROM work.jobs WHERE state = 'done' AND finished_at < now() - make_interval(days => %s)",
                        (days,)).rowcount


def turn(conn, name):
    """Seconds to wait before calling the service `name` (0 when it has no limit). None: its daily cap is used up."""
    row = conn.execute(
        """UPDATE work.limits SET next_at = greatest(now(), next_at) + every, day = current_date,
                  used = CASE WHEN day = current_date THEN used + 1 ELSE 1 END
           WHERE name = %s AND (daily_max IS NULL OR (CASE WHEN day = current_date THEN used ELSE 0 END) < daily_max)
           RETURNING extract(epoch FROM next_at - every - now())::float AS wait""", (name,)).fetchone()
    if row:
        return max(0.0, row["wait"])
    known = conn.execute("SELECT 1 FROM work.limits WHERE name = %s", (name,)).fetchone()
    return None if known else 0.0


def counts(conn):
    """{kind: {state: n}} for monitoring."""
    out = {}
    for row in conn.execute("SELECT kind, state, count(*) AS n FROM work.jobs GROUP BY 1, 2").fetchall():
        out.setdefault(row["kind"], {})[row["state"]] = row["n"]
    return out
