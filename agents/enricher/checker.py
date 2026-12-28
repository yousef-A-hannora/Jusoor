"""Data freshness checker for Gold companies and bounce-to-demote re-checks.

Flags stale, incomplete, placeholder, or bounced Gold company records so they can be
queued for re-enrichment (priority 2) without blocking live client tickets.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from agents.scorer.evidence import (
    FREEMAIL_DOMAINS,
    is_company_email,
    is_placeholder_url,
    normalize_phone,
    normalize_website,
)
from shared import mq
from shared.tickets import OPT_OUT_FILTER

CheckerStatus = Literal["ok", "suspicious", "demote"]


@dataclass
class CheckerVerdict:
    status: CheckerStatus
    reasons: list[str] = field(default_factory=list)


def check_company_record(
    company: dict[str, Any],
    bounce_count: int = 0,
    *,
    is_stale: bool = False,
) -> CheckerVerdict:
    """Evaluate a company record and return an ok/suspicious/demote verdict with reasons."""
    demote_reasons: list[str] = []
    suspicious_reasons: list[str] = []

    if bounce_count >= 2:
        demote_reasons.append(f"bounce_count_threshold ({bounce_count} bounces reported)")
    elif bounce_count == 1:
        suspicious_reasons.append("single_bounce_reported")

    if is_stale:
        suspicious_reasons.append("stale_gold_record")

    phone = company.get("phone")
    has_phone = bool(phone is not None and str(phone).strip())
    if has_phone:
        if normalize_phone(str(phone), country=company.get("country")) is None:
            suspicious_reasons.append("invalid_or_placeholder_phone")

    email = company.get("email")
    has_email = bool(email is not None and str(email).strip())
    if has_email:
        cleaned_email = str(email).strip().lower()
        domain_part = cleaned_email.partition("@")[2] if "@" in cleaned_email else ""
        if (
            domain_part in FREEMAIL_DOMAINS
            or any(domain_part.endswith("." + fm) for fm in FREEMAIL_DOMAINS)
            or not is_company_email(cleaned_email)
        ):
            suspicious_reasons.append("freemail_or_personal_email")

    website = company.get("website")
    domain = company.get("domain")
    bad_domain = False
    if website is not None and str(website).strip():
        ws = str(website).strip()
        if is_placeholder_url(ws) or normalize_website(ws) is None:
            bad_domain = True
    if not bad_domain and domain is not None and str(domain).strip():
        if is_placeholder_url(str(domain).strip()):
            bad_domain = True
    if bad_domain:
        demote_reasons.append("placeholder_or_dead_domain")

    data_level = str(company.get("data_level") or "gold").lower()
    if data_level == "gold":
        desc = str(company.get("description") or "").strip()
        ind = str(company.get("industry") or "").strip()
        if len(desc) < 10:
            suspicious_reasons.append("missing_description_on_gold")
        if not ind:
            suspicious_reasons.append("missing_industry_on_gold")
        if not has_phone and not has_email:
            suspicious_reasons.append("missing_contact_on_gold")

    if demote_reasons:
        return CheckerVerdict(status="demote", reasons=[*demote_reasons, *suspicious_reasons])
    if suspicious_reasons:
        return CheckerVerdict(status="suspicious", reasons=suspicious_reasons)
    return CheckerVerdict(status="ok", reasons=[])


def find_stale_or_suspicious_gold(conn, days: int = 90, limit: int = 200) -> list[tuple[int, CheckerVerdict]]:
    """Return [(company_id, CheckerVerdict)] for stale or data-quality-flagged Gold companies."""
    days = max(1, int(days))
    limit = max(1, int(limit))
    rows = conn.execute(
        """SELECT c.company_id, c.company_name, c.country, c.industry, c.description,
                  c.phone, c.email, c.website, c.domain, c.data_level,
                  coalesce(fb.bounces, 0) AS bounce_count,
                  (coalesce(e.last_try_at, c.last_seen_at) <= now() - make_interval(days => %s)) AS is_stale
           FROM core.companies c
           LEFT JOIN core.enrichment_state e ON e.company_id = c.company_id
           LEFT JOIN (
               SELECT l.company_id, count(*) AS bounces
               FROM app.lead_feedback f
               JOIN app.ticket_leads l ON l.lead_id = f.lead_id
               WHERE f.outcome IN ('bounced', 'wrong_number', 'closed_company')
               GROUP BY l.company_id
           ) fb ON fb.company_id = c.company_id
           WHERE c.data_level = 'gold'
             AND NOT EXISTS (
                 SELECT 1 FROM work.jobs j
                 WHERE j.kind = 'enrich' AND j.key = c.company_id::text
                   AND j.state IN ('queued', 'running')
             )
             """ + OPT_OUT_FILTER + """
             AND (
                 coalesce(fb.bounces, 0) >= 1
                 OR coalesce(e.last_try_at, c.last_seen_at) <= now() - make_interval(days => %s)
                 OR c.description IS NULL OR length(trim(c.description)) < 10
                 OR c.industry IS NULL OR trim(c.industry) = ''
                 OR (c.phone IS NULL AND c.email IS NULL)
                 OR c.email ~* '@(gmail|yahoo|hotmail|outlook|live|icloud|mail|yandex|protonmail)\\.'
                 OR c.domain ~* '(^|\\.)(example\\.(com|org|net)|localhost|invalid|test)$'
             )
           ORDER BY coalesce(fb.bounces, 0) DESC, coalesce(e.last_try_at, c.last_seen_at) ASC, c.company_id
           LIMIT %s""",
        (days, days, limit),
    ).fetchall()

    flagged: list[tuple[int, CheckerVerdict]] = []
    for row in rows:
        verdict = check_company_record(
            row,
            bounce_count=int(row.get("bounce_count") or 0),
            is_stale=bool(row.get("is_stale")),
        )
        if verdict.status != "ok":
            flagged.append((int(row["company_id"]), verdict))
    return flagged


def enqueue_rechecks(conn, days: int = 90, limit: int = 200) -> int:
    """Enqueue priority-2 enrich jobs for stale or suspicious Gold companies."""
    flagged = find_stale_or_suspicious_gold(conn, days=days, limit=limit)
    if not flagged:
        return 0
    mq.put_many(conn, "enrich", [(company_id, 0) for company_id, _ in flagged], priority=2)
    return len(flagged)
