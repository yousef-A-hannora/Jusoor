"""Weekly KPI, feed health, audit sampling & optional weight-calibration report for signal-collector.

Usage:
    python -m agents.signal_collector.report
    python -m agents.signal_collector.report --audit-sample 20 --audit-out audit.json
    python -m agents.signal_collector.report --calibrate --min-outcomes 20 --sector general
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from agents.enricher.backlog import CONSUMER
from agents.scorer.evidence import scrub_pii_text
from agents.scorer.feedback import WeightCalibrator
from agents.scorer.schemas import LeadOutcome
from agents.scorer.weights import WeightProfile
from agents.signal_collector.planner import MAX_FEED_FAILURES
from shared.db.setup import connect

load_dotenv()


def build_kpi_report(conn, *, audit_sample: int = 20) -> dict[str, Any]:
    """Read-only Postgres KPI snapshot: signals, Gold B2B coverage, Hot ticket rate, feed health & audit sample."""
    by_type_rows = conn.execute(
        """SELECT signal_type,
                  count(*) AS total,
                  count(*) FILTER (WHERE collected_at >= now() - interval '7 days') AS last_7d,
                  count(*) FILTER (WHERE expires_at IS NULL OR expires_at >= current_date) AS active
           FROM analytics.fact_signal
           GROUP BY signal_type
           ORDER BY total DESC, signal_type"""
    ).fetchall()

    by_source_rows = conn.execute(
        """SELECT coalesce(source_kind, source, 'unknown') AS source_kind,
                  count(*) AS total,
                  count(*) FILTER (WHERE collected_at >= now() - interval '7 days') AS last_7d,
                  count(*) FILTER (WHERE expires_at IS NULL OR expires_at >= current_date) AS active
           FROM analytics.fact_signal
           GROUP BY 1
           ORDER BY total DESC, 1"""
    ).fetchall()

    cov = conn.execute(
        """SELECT count(*) AS total_b2b_gold,
                  count(*) FILTER (WHERE EXISTS (
                      SELECT 1 FROM analytics.fact_signal s
                      WHERE s.company_key = c.company_key
                        AND coalesce(s.published_date, s.collected_at::date) >= current_date - 365
                        AND (s.expires_at IS NULL OR s.expires_at >= current_date)
                  )) AS with_recent_signal_12m
           FROM core.companies c
           WHERE c.data_level = 'gold'
             AND coalesce(c.industry, '') !~* %s""",
        (CONSUMER,),
    ).fetchone() or {"total_b2b_gold": 0, "with_recent_signal_12m": 0}
    total_gold = int(cov["total_b2b_gold"] or 0)
    with_sig = int(cov["with_recent_signal_12m"] or 0)
    cov_pct = round(100.0 * with_sig / total_gold, 2) if total_gold else 0.0

    hot_stats = {"watched_or_done_tickets": 0, "tickets_with_hot_lead": 0, "hot_rate_pct": 0.0}
    if conn.execute("SELECT to_regclass('app.tickets') AS t").fetchone()["t"] is not None:
        ht = conn.execute(
            """SELECT count(*) AS total,
                      count(*) FILTER (WHERE EXISTS (
                          SELECT 1 FROM app.ticket_leads l
                          WHERE l.ticket_id = t.ticket_id AND l.band = 'hot' AND l.state = 'scored'
                      )) AS with_hot
               FROM app.tickets t
               WHERE t.status = 'done' OR (t.status = 'scoring' AND t.watch_until > now())"""
        ).fetchone() or {"total": 0, "with_hot": 0}
        t_tot = int(ht["total"] or 0)
        t_hot = int(ht["with_hot"] or 0)
        hot_stats = {
            "watched_or_done_tickets": t_tot,
            "tickets_with_hot_lead": t_hot,
            "hot_rate_pct": round(100.0 * t_hot / t_tot, 2) if t_tot else 0.0,
        }

    feed_rows: list[dict[str, Any]] = []
    if conn.execute("SELECT to_regclass('analytics.signal_feed_state') AS t").fetchone()["t"] is not None:
        for r in conn.execute(
            """SELECT feed_name, kind, url, enabled, last_run_at, last_ok_at,
                      consecutive_failures, last_error
               FROM analytics.signal_feed_state
               ORDER BY feed_name"""
        ).fetchall():
            fails = int(r["consecutive_failures"] or 0)
            feed_rows.append({
                "feed_name": r["feed_name"],
                "kind": r["kind"],
                "url": r["url"],
                "enabled": bool(r["enabled"]),
                "last_run_at": r["last_run_at"].isoformat() if r["last_run_at"] else None,
                "last_ok_at": r["last_ok_at"].isoformat() if r["last_ok_at"] else None,
                "consecutive_failures": fails,
                "last_error": r["last_error"],
                "degraded": fails > 0,
                "paused_max_failures": fails >= MAX_FEED_FAILURES,
            })

    sample_rows: list[dict[str, Any]] = []
    if audit_sample > 0:
        for r in conn.execute(
            """SELECT signal_id, company_key, signal_type, evidence, quote,
                      evidence_url, confidence, verifier_model, published_date, expires_at
               FROM analytics.fact_signal
               ORDER BY random()
               LIMIT %s""",
            (int(audit_sample),),
        ).fetchall():
            sample_rows.append({
                "signal_id": r["signal_id"],
                "company_key": r["company_key"],
                "signal_type": r["signal_type"],
                "evidence": scrub_pii_text(r["evidence"]),
                "quote": scrub_pii_text(r["quote"]) if r["quote"] else None,
                "evidence_url": r["evidence_url"],
                "confidence": float(r["confidence"]) if r["confidence"] is not None else None,
                "verifier_model": r["verifier_model"],
                "published_date": r["published_date"].isoformat() if r["published_date"] else None,
                "expires_at": r["expires_at"].isoformat() if r["expires_at"] else None,
            })

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "signals_by_type": [dict(r) for r in by_type_rows],
        "signals_by_source_kind": [dict(r) for r in by_source_rows],
        "gold_b2b_coverage": {
            "total_b2b_gold": total_gold,
            "with_recent_signal_12m": with_sig,
            "coverage_pct": cov_pct,
        },
        "hot_lead_tickets": hot_stats,
        "feed_health": feed_rows,
        "audit_sample": sample_rows,
    }


def calibrate_from_outcomes(
    outcomes: list[LeadOutcome],
    *,
    sector: str = "general",
    min_outcomes: int = 20,
    base_profile: WeightProfile | None = None,
) -> dict[str, Any]:
    """Dry-run L2-regularized calibration without overwriting production weights."""
    filtered = [o for o in outcomes if o.feature_vector and (not sector or sector == "all" or o.sector == sector)]
    if len(filtered) < min_outcomes:
        return {
            "calibrated": False,
            "sector": sector,
            "samples_available": len(filtered),
            "min_outcomes": min_outcomes,
            "reason": f"insufficient_outcomes ({len(filtered)} < {min_outcomes})",
        }
    calibrator = WeightCalibrator()
    profile, report = calibrator.fit(filtered, base_profile=base_profile, sector=sector)
    return {
        "calibrated": True,
        "sector": sector,
        "samples_used": report.samples_used,
        "positive_samples": report.positive_samples,
        "negative_samples": report.negative_samples,
        "previous_version": report.previous_version,
        "new_version": profile.version,
        "weights_before": report.weights_before,
        "weights_after": report.weights_after,
        "weight_deltas": report.weight_deltas,
    }


def load_outcomes_from_db(conn, *, sector: str | None = None) -> list[LeadOutcome]:
    if conn.execute("SELECT to_regclass('analytics.scorer_outcomes') AS t").fetchone()["t"] is None:
        return []
    if sector and sector != "all":
        rows = conn.execute(
            """SELECT company_key, sector, outcome, reason, feature_vector, recorded_at
               FROM analytics.scorer_outcomes
               WHERE sector = %s
               ORDER BY recorded_at DESC""",
            (sector,),
        ).fetchall()
    else:
        rows = conn.execute(
            """SELECT company_key, sector, outcome, reason, feature_vector, recorded_at
               FROM analytics.scorer_outcomes
               ORDER BY recorded_at DESC"""
        ).fetchall()
    return [
        LeadOutcome(
            company_id=str(r["company_key"]),
            sector=str(r["sector"]),
            outcome=r["outcome"],
            reason=r["reason"],
            feature_vector=dict(r["feature_vector"] or {}),
            recorded_at=r["recorded_at"].isoformat() if hasattr(r["recorded_at"], "isoformat") else str(r["recorded_at"]),
        )
        for r in rows
    ]


def format_report_text(report: dict[str, Any]) -> str:
    cov = report["gold_b2b_coverage"]
    hot = report["hot_lead_tickets"]
    lines = [
        f"Jusoor Signal-Collector KPI Report ({report['generated_at']})",
        f"Gold B2B coverage (12m): {cov['with_recent_signal_12m']}/{cov['total_b2b_gold']} ({cov['coverage_pct']}%)",
        f"Tickets with Hot (75+) lead: {hot['tickets_with_hot_lead']}/{hot['watched_or_done_tickets']} ({hot['hot_rate_pct']}%)",
        "",
        "Signals by type:",
    ]
    if report["signals_by_type"]:
        for r in report["signals_by_type"]:
            lines.append(f"  - {r['signal_type']}: total={r['total']} active={r['active']} last_7d={r['last_7d']}")
    else:
        lines.append("  (none)")
    lines.append("")
    lines.append("Signals by source_kind:")
    if report["signals_by_source_kind"]:
        for r in report["signals_by_source_kind"]:
            lines.append(f"  - {r['source_kind']}: total={r['total']} active={r['active']} last_7d={r['last_7d']}")
    else:
        lines.append("  (none)")
    lines.append("")
    degraded = [f for f in report["feed_health"] if f["degraded"]]
    lines.append(f"Feed health: {len(report['feed_health'])} registered, {len(degraded)} degraded")
    for f in degraded:
        flag = " [PAUSED]" if f["paused_max_failures"] else ""
        lines.append(f"  ! {f['feed_name']} ({f['kind']}): fails={f['consecutive_failures']}{flag} err={f['last_error']}")
    lines.append(f"Audit sample rows: {len(report['audit_sample'])}")
    if "calibration" in report:
        cal = report["calibration"]
        if cal.get("calibrated"):
            lines.append(f"Calibration ({cal['sector']}, n={cal['samples_used']}): {cal['weights_before']} -> {cal['weights_after']}")
        else:
            lines.append(f"Calibration skipped: {cal.get('reason')}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Weekly KPI, feed health & calibration report for signal-collector.")
    parser.add_argument("--audit-sample", type=int, default=20, help="Random sample size from analytics.fact_signal.")
    parser.add_argument("--audit-out", type=str, default=None, help="Optional JSON output path.")
    parser.add_argument("--calibrate", action="store_true", help="Run dry-run WeightCalibrator from analytics.scorer_outcomes.")
    parser.add_argument("--min-outcomes", type=int, default=20, help="Minimum outcomes required for calibration.")
    parser.add_argument("--sector", type=str, default="general", help="Sector filter for --calibrate (or 'all').")
    args = parser.parse_args(argv)

    with connect() as conn:
        report = build_kpi_report(conn, audit_sample=max(0, args.audit_sample))
        if args.calibrate:
            outcomes = load_outcomes_from_db(conn, sector=args.sector)
            report["calibration"] = calibrate_from_outcomes(
                outcomes, sector=args.sector, min_outcomes=max(1, args.min_outcomes)
            )

    print(format_report_text(report))
    if args.audit_out:
        out_path = Path(args.audit_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
