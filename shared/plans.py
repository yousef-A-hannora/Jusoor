"""Hybrid SaaS plans, lead quotas, and country gating. Every account has a plan; a new one is `free`.

    python -m shared.plans <email> <free|starter|growth|scale|agency>       gives an account another plan"""

from __future__ import annotations

from typing import Any

from shared import settings
from shared.db.duckdb_repository import normalize_country_codes

# Leads the plan gives: `free` once for a new client, the others every month. The free number is
# a setting of the dashboard (shared/settings.py). The paid numbers are what their searches gave
# before (15, 50, 150 and 400 searches of 50 scored leads).
PLAN_PRESETS: dict[str, dict[str, Any]] = {
    "free": {"lead_limit": None, "every_month": False, "signals_addon": False},
    "starter": {"lead_limit": 750, "every_month": True, "signals_addon": False},
    "growth": {"lead_limit": 2500, "every_month": True, "signals_addon": False},
    "scale": {"lead_limit": 7500, "every_month": True, "signals_addon": True},
    "agency": {"lead_limit": 20000, "every_month": True, "signals_addon": True},
}


class QuotaExceededError(PermissionError):
    """Raised when a user has used all the leads of the plan."""


class CountryNotAllowedError(PermissionError):
    """Raised when a user requests countries outside their plan's allowed_countries."""


def ensure_plan(conn, user_id) -> None:
    """The free plan for an account that has none (accounts from before the plans)."""
    conn.execute(
        """INSERT INTO app.user_plans (user_id, plan_tier, signals_addon) VALUES (%s, 'free', %s)
           ON CONFLICT (user_id) DO NOTHING""", (user_id, PLAN_PRESETS["free"]["signals_addon"]))


def set_plan(conn, email: str, tier: str) -> bool:
    return conn.execute(
        """INSERT INTO app.user_plans (user_id, plan_tier, signals_addon) SELECT user_id, %s, %s FROM app.users WHERE email = %s
           ON CONFLICT (user_id) DO UPDATE SET plan_tier = EXCLUDED.plan_tier, lead_limit = NULL,
                                               signals_addon = EXCLUDED.signals_addon, updated_at = now()""",
        (tier, PLAN_PRESETS[tier]["signals_addon"], email.strip().lower())).rowcount == 1


def _leads_used(conn, user_id, every_month: bool) -> int:
    """Leads the client got, and the ones being scored now. One that could not be scored is not counted."""
    row = conn.execute(
        """SELECT count(*) AS n FROM app.ticket_leads l JOIN app.tickets t USING (ticket_id)
           WHERE t.user_id = %s AND (NOT %s OR l.created_at >= date_trunc('month', now()))
             AND (l.state = 'scored' OR (l.state = 'to_score' AND l.first_batch AND t.status <> 'cancelled'))""",
        (user_id, every_month)).fetchone()
    return int(row["n"]) if row else 0


def _quota(conn, user_id, lock: bool = False) -> dict[str, Any]:
    ensure_plan(conn, user_id)
    plan = conn.execute(
        """SELECT plan_tier, lead_limit, extra_leads, allowed_countries, signals_addon
           FROM app.user_plans WHERE user_id = %s""" + (" FOR UPDATE" if lock else ""), (user_id,)).fetchone()
    preset = PLAN_PRESETS[plan["plan_tier"]]
    limit = plan["lead_limit"] if plan["lead_limit"] is not None else preset["lead_limit"]
    if limit is None:
        limit = settings.get(conn, "free_leads")
    limit = int(limit) + int(plan["extra_leads"])
    used = _leads_used(conn, user_id, preset["every_month"])
    return {"configured": True, "plan_tier": plan["plan_tier"], "lead_limit": limit, "every_month": preset["every_month"],
            "leads_used": used, "leads_remaining": max(0, limit - used),
            "allowed_countries": list(plan["allowed_countries"] or []), "signals_addon": bool(plan["signals_addon"])}


def get_plan_status(conn, user_id) -> dict[str, Any]:
    """The user's plan, the leads used and left, and the allowed countries."""
    return _quota(conn, user_id)


def leads_left(conn, user_id) -> int:
    """Inside the transaction that adds leads: the plan's row stays locked, so two searches cannot both take the last ones."""
    return _quota(conn, user_id, lock=True)["leads_remaining"]


def check_quota_and_countries(conn, user_id, countries: list[str] | None = None) -> dict[str, Any]:
    """Lock the user's plan row inside the transaction that starts a search, and enforce the quota and the countries."""
    plan = _quota(conn, user_id, lock=True)
    if not plan["leads_remaining"]:
        raise QuotaExceededError(f"Lead quota reached ({plan['leads_used']}/{plan['lead_limit']}) for plan '{plan['plan_tier']}'.")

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

    return plan


if __name__ == "__main__":
    import sys

    from shared.db.setup import connect

    if len(sys.argv) != 3 or sys.argv[2] not in PLAN_PRESETS:
        sys.exit(__doc__)
    with connect() as connection:
        print("done" if set_plan(connection, sys.argv[1], sys.argv[2]) else "no account with this email")
