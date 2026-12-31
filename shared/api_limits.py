"""Database-backed user request limits, consistent across API workers."""

from __future__ import annotations

from fastapi import HTTPException


def enforce_user_limit(conn, user_id, endpoint: str, *, maximum: int, window_seconds: int) -> None:
    """Consume one fixed-window request slot or return a clear 429 response."""
    with conn.transaction():
        # Serialize requests per account so concurrent workers cannot race past the limit.
        conn.execute("SELECT user_id FROM app.users WHERE user_id = %s FOR UPDATE", (user_id,))
        conn.execute(
            "DELETE FROM app.api_usage_limits WHERE user_id = %s AND endpoint = %s "
            "AND created_at < now() - interval '1 day'",
            (user_id, endpoint),
        )
        row = conn.execute(
            """SELECT count(*) AS n,
                      greatest(1, ceil(extract(epoch FROM (%s::int * interval '1 second') -
                        (now() - min(created_at)))))::int AS retry_after
               FROM app.api_usage_limits
               WHERE user_id = %s AND endpoint = %s
                 AND created_at >= now() - (%s::int * interval '1 second')""",
            (window_seconds, user_id, endpoint, window_seconds),
        ).fetchone()
        if int(row["n"]) >= maximum:
            raise HTTPException(
                status_code=429,
                detail=f"Too many {endpoint.replace('_', ' ')} requests. Try again later.",
                headers={"Retry-After": str(int(row["retry_after"]))},
            )
        conn.execute(
            "INSERT INTO app.api_usage_limits (user_id, endpoint) VALUES (%s, %s)",
            (user_id, endpoint),
        )
