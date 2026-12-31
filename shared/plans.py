"""Hybrid SaaS plans, monthly run quotas, and country gating. Every account has a plan; a new one is `free`.

    python -m shared.plans <email> <free|starter|growth|scale|agency>       gives an account another plan"""

from __future__ import annotations

from typing import Any

from shared.db.duckdb_repository import normalize_country_codes

PLAN_PRESETS: dict[str, dict[str, Any]] = {
    "free": {
        "monthly_run_limit": 3,
        "allowed_countries_count": 1,
        "signals_addon": False,
    },
    "starter": {
        "monthly_run_limit": 15,
        "allowed_countries_count": 1,
        "signals_addon": False,
    },
    "growth": {
        "monthly_run_limit": 50,
        "allowed_countries_count": 4,
        "signals_addon": False,
    },
    "scale": {
        "monthly_run_limit": 150,
        "allowed_countries_count": 4,
        "signals_addon": True,
    },
    "agency": {
        "monthly_run_limit": 400,
        "allowed_countries_count": 4,
        "signals_addon": True,
    },
}


class QuotaExceededError(PermissionError):
    """Raised when a user has exhausted monthly ticket runs + overage runs."""


class CountryNotAllowedError(PermissionError):
    """Raised when a user requests countries outside their plan's allowed_countries."""


def ensure_plan(conn, user_id) -> None:
    """The free plan for an account that has none (accounts from before the plans)."""
    conn.execute(
        """INSERT INTO app.user_plans (user_id, plan_tier, monthly_run_limit, signals_addon) VALUES (%s, 'free', %s, %s)
           ON CONFLICT (user_id) DO NOTHING""",
        (user_id, PLAN_PRESETS["free"]["monthly_run_limit"], PLAN_PRESETS["free"]["signals_addon"]))


def set_plan(conn, email: str, tier: str) -> bool:
    preset = PLAN_PRESETS[tier]
    return conn.execute(
        """INSERT INTO app.user_plans (user_id, plan_tier, monthly_run_limit, signals_addon)
           SELECT user_id, %s, %s, %s FROM app.users WHERE email = %s
           ON CONFLICT (user_id) DO UPDATE SET plan_tier = EXCLUDED.plan_tier, monthly_run_limit = EXCLUDED.monthly_run_limit,
                                               signals_addon = EXCLUDED.signals_addon, updated_at = now()""",
        (tier, preset["monthly_run_limit"], preset["signals_addon"], email.strip().lower())).rowcount == 1


def _runs_this_month(conn, user_id) -> int:
    """A cancelled search counts too, once it has a profile: its results can be read, and the LLM was paid."""
    row = conn.execute(
        """SELECT count(*) AS n FROM app.tickets
           WHERE user_id = %s
             AND (status <> 'cancelled' OR profile_id IS NOT NULL)
             AND created_at >= date_trunc('month', now())""",
        (user_id,),
    ).fetchone()
    return int(row["n"]) if row else 0


def get_plan_status(conn, user_id) -> dict[str, Any]:
    """Return the user's plan, quota usage, remaining runs, and allowed countries."""
    ensure_plan(conn, user_id)
    plan = conn.execute(
        """SELECT plan_tier, monthly_run_limit, overage_runs, allowed_countries, signals_addon, workspace_id
           FROM app.user_plans WHERE user_id = %s""",
        (user_id,),
    ).fetchone()
    used = _runs_this_month(conn, user_id)
    total_limit = int(plan["monthly_run_limit"]) + int(plan["overage_runs"])
    return {
        "configured": True,
        "plan_tier": plan["plan_tier"],
        "monthly_run_limit": int(plan["monthly_run_limit"]),
        "overage_runs": int(plan["overage_runs"]),
        "runs_used": used,
        "runs_remaining": max(0, total_limit - used),
        "allowed_countries": list(plan["allowed_countries"] or []),
        "signals_addon": bool(plan["signals_addon"]),
    }


def check_quota_and_countries(conn, user_id, countries: list[str] | None = None) -> dict[str, Any]:
    """Lock the user's plan row FOR UPDATE inside a ticket-creation tx and enforce quota & countries."""
    ensure_plan(conn, user_id)
    plan = conn.execute(
        """SELECT plan_tier, monthly_run_limit, overage_runs, allowed_countries, signals_addon
           FROM app.user_plans WHERE user_id = %s FOR UPDATE""",
        (user_id,),
    ).fetchone()
    total_limit = int(plan["monthly_run_limit"]) + int(plan["overage_runs"])
    used = _runs_this_month(conn, user_id)
    if used >= total_limit:
        raise QuotaExceededError(
            f"Monthly run quota reached ({used}/{total_limit}) for plan '{plan['plan_tier']}'."
        )

    if countries:
        allowed = {c.upper() for c in (plan["allowed_countries"] or [])}
        requested: set[str] = set()
        for raw in countries:
            s = str(raw).strip()
            if not s:
                continue
            mapped = normalize_country_codes([s])
            requested.update(mapped if mapped else [s.upper()])
        disallowed = sorted(requested - allowed)
        if disallowed:
            raise CountryNotAllowedError(
                f"Countries not allowed on plan '{plan['plan_tier']}': {', '.join(disallowed)}"
            )

    return {
        "configured": True,
        "plan_tier": plan["plan_tier"],
        "runs_used": used,
        "runs_remaining": max(0, total_limit - used - 1),
    }


if __name__ == "__main__":
    import sys

    from shared.db.setup import connect

    if len(sys.argv) != 3 or sys.argv[2] not in PLAN_PRESETS:
        sys.exit(__doc__)
    with connect() as connection:
        print("done" if set_plan(connection, sys.argv[1], sys.argv[2]) else "no account with this email")
