"""Sample random Bronze records from DuckDB (read-only), enrich them, and save a JSON report."""

import argparse
import functools
import json
import math
import random
import statistics
import time
from collections import Counter
from pathlib import Path
from typing import Any

import duckdb

from agents.enricher.__main__ import build_pipeline
from agents.enricher.config import get_enricher_settings
from shared.schemas.enrichment_schemas import ENRICHABLE_FIELDS, EnrichmentJob

COLUMNS = [
    "company_id",
    "company_key",
    "company_name",
    "country",
    "city",
    "industry",
    "domain",
    "website",
    "email",
    "phone",
    "description",
    "address",
]


def _load_seen_ids(path: Path) -> set[int]:
    if not path.exists():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {int(x) for x in data}
    except Exception:
        return set()


def _save_seen_ids(path: Path, seen: set[int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sorted(seen)), encoding="utf-8")


def sample_bronze_records(
    duckdb_path: str | Path,
    *,
    limit: int = 10,
    seed: int | None = None,
    exclude_ids: set[int] | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """Read random Bronze records strictly with read_only=True, excluding already-seen IDs."""
    chosen_seed = seed if seed is not None else random.randint(1, 1_000_000)
    exclude_clause = ""
    if exclude_ids:
        id_list = ", ".join(str(int(i)) for i in sorted(exclude_ids))
        exclude_clause = f"AND company_id NOT IN ({id_list})"
    con = duckdb.connect(str(duckdb_path), read_only=True)
    try:
        rows = con.sql(
            f"""
            SELECT {", ".join(COLUMNS)}
            FROM bronze.companies
            WHERE company_name IS NOT NULL
              AND length(trim(company_name)) >= 4
              AND country IN ('EG', 'SA', 'AE', 'KW')
              {exclude_clause}
            USING SAMPLE {int(limit)} ROWS (reservoir, {int(chosen_seed)})
            """
        ).fetchall()
    finally:
        con.close()
    return chosen_seed, [dict(zip(COLUMNS, row)) for row in rows]


def _wrap_timer(obj: Any, attr: str, stage: str, bucket: dict[str, dict[str, float]]) -> None:
    """Track exclusive time for synchronous stages, including calls that raise."""
    orig = getattr(obj, attr, None)
    if orig is None or not callable(orig):
        return

    @functools.wraps(orig)
    def timed(*args: Any, **kwargs: Any) -> Any:
        before = sum(entry["seconds"] for entry in bucket.values())
        t0 = time.monotonic()
        try:
            return orig(*args, **kwargs)
        finally:
            dt = time.monotonic() - t0
            # Facebook lookup can call the instrumented fetcher internally.
            nested = sum(entry["seconds"] for entry in bucket.values()) - before
            entry = bucket.setdefault(stage, {"seconds": 0.0, "calls": 0})
            entry["seconds"] += max(0.0, dt - nested)
            entry["calls"] += 1

    setattr(obj, attr, timed)


def _format_timing(bucket: dict[str, dict[str, float]], total_seconds: float) -> dict[str, Any]:
    out: dict[str, Any] = {}
    accounted = 0.0
    for stage, data in sorted(bucket.items(), key=lambda kv: kv[1]["seconds"], reverse=True):
        secs = round(data["seconds"], 3)
        accounted += data["seconds"]
        out[stage] = {
            "seconds": secs,
            "calls": int(data["calls"]),
            "mean_ms": round(1000 * data["seconds"] / data["calls"], 2) if data["calls"] else 0.0,
            "pct": round((data["seconds"] / total_seconds) * 100.0, 1) if total_seconds > 0 else 0.0,
        }
    other = max(0.0, total_seconds - accounted)
    if other >= 0.005:
        out["other"] = {
            "seconds": round(other, 3),
            "calls": 0,
            "mean_ms": None,
            "pct": round((other / total_seconds) * 100.0, 1) if total_seconds > 0 else 0.0,
        }
    return out


def enrich_random_bronze(
    *,
    duckdb_path: str | Path,
    limit: int = 10,
    seed: int | None = None,
    out_path: str | Path = "data/enricher/bronze_random_sample.json",
    seen_path: str | Path = "data/enricher/seen_bronze_ids.json",
    reset_seen: bool = False,
) -> dict[str, Any]:
    run_t0 = time.monotonic()
    sp = Path(seen_path)
    seen_ids = set() if reset_seen else _load_seen_ids(sp)
    # Only exclude previously seen IDs when picking a fresh random batch (no explicit --seed)
    exclude = seen_ids if seed is None else None
    sample_t0 = time.monotonic()
    chosen_seed, records = sample_bronze_records(duckdb_path, limit=limit, seed=seed, exclude_ids=exclude)
    sampling_seconds = round(time.monotonic() - sample_t0, 3)
    if seed is None:
        seen_ids.update(int(r["company_id"]) for r in records)
        _save_seen_ids(sp, seen_ids)

    pipeline = build_pipeline(dry_run=True)
    record_bucket: dict[str, dict[str, float]] = {}
    run_bucket: dict[str, dict[str, float]] = {}
    _wrap_timer(pipeline.search_tool, "search", "search", record_bucket)
    _wrap_timer(pipeline.fetcher, "fetch", "fetch", record_bucket)
    _wrap_timer(pipeline.social_tool, "fetch_page_text", "facebook_fetch", record_bucket)
    _wrap_timer(pipeline.social_tool, "judge_fn", "llm_judge", record_bucket)
    _wrap_timer(pipeline.extractor, "extract", "llm_extract", record_bucket)

    items: list[dict[str, Any]] = []
    for idx, rec in enumerate(records, start=1):
        known = {k: v for k, v in rec.items() if v is not None and k not in ("company_id", "company_key")}
        missing = [f for f in ENRICHABLE_FIELDS if not known.get(f)]
        job = EnrichmentJob(
            company_id=int(rec["company_id"]),
            company_key=str(rec["company_key"]),
            company_name=str(rec["company_name"]),
            country=str(rec["country"]),
            city=rec.get("city"),
            known=known,
            missing_fields=missing,
            tier="bronze",
            dry_run=True,
        )
        record_bucket.clear()
        res = pipeline.enrich(job)
        for stage, data in record_bucket.items():
            agg = run_bucket.setdefault(stage, {"seconds": 0.0, "calls": 0})
            agg["seconds"] += data["seconds"]
            agg["calls"] += data["calls"]
        item_timings = _format_timing(record_bucket, res.seconds)
        promoted = res.new_level != res.previous_level

        item = {
            "company_id": job.company_id,
            "company_name": job.company_name,
            "country": job.country,
            "city": job.city,
            "before": known,
            "missing_before": missing,
            "status": res.status,
            "level_change": f"{res.previous_level} -> {res.new_level}",
            "promoted": promoted,
            "identity_confidence": res.identity_confidence,
            "seconds": res.seconds,
            "timings": item_timings,
            "queries_used": res.queries_used,
            "pages_read": res.pages_read,
            "enriched_fields": {
                k: v.model_dump() for k, v in res.filled.items()
            },
            "still_missing": res.still_missing,
            "notes": res.notes,
            "llm_usage": res.llm_usage,
        }
        items.append(item)
        print(
            f"[{idx:2d}/{len(records)}] [{res.status:9s}] {job.company_name[:34]:34s} "
            f"({job.country}/{str(job.city or '-')[:12]}) | {res.previous_level}->{res.new_level:6s} "
            f"| filled={len(res.filled)}/{len(missing)} | {res.seconds:5.2f}s"
        )

    total_wall = round(time.monotonic() - run_t0, 3)
    secs_list = sorted(i["seconds"] for i in items)
    enrich_seconds = round(sum(secs_list), 3)
    # Nearest-rank percentile retains the slowest observation in small samples.
    p95_idx = math.ceil(0.95 * len(secs_list)) - 1
    timing_summary = {
        "total_wall_seconds": total_wall,
        "sampling_seconds": sampling_seconds,
        "enrich_seconds": enrich_seconds,
        "min_seconds": round(secs_list[0], 3) if secs_list else 0.0,
        "median_seconds": round(statistics.median(secs_list), 3) if secs_list else 0.0,
        "mean_seconds": round(statistics.mean(secs_list), 3) if secs_list else 0.0,
        "p95_seconds": round(secs_list[p95_idx], 3) if secs_list else 0.0,
        "max_seconds": round(secs_list[-1], 3) if secs_list else 0.0,
        "est_records_per_hour": round((len(items) / enrich_seconds) * 3600, 1) if enrich_seconds > 0 else 0.0,
        "by_stage": _format_timing(run_bucket, enrich_seconds),
        "slowest_records": [
            {"company_id": i["company_id"], "company_name": i["company_name"], "seconds": i["seconds"]}
            for i in sorted(items, key=lambda x: x["seconds"], reverse=True)[:3]
        ],
    }

    usage = Counter()
    for item in items:
        usage.update(item["llm_usage"])
    status_counts = dict(Counter(i["status"] for i in items))
    total_missing = sum(len(i["missing_before"]) for i in items)
    total_filled = sum(len(i["enriched_fields"]) for i in items)
    report = {
        "summary": {
            "seed": chosen_seed,
            "total": len(items),
            "status_counts": status_counts,
            "promoted": sum(1 for i in items if i["promoted"]),
            "to_gold": sum(1 for i in items if i["level_change"].endswith("-> gold")),
            "to_silver": sum(1 for i in items if i["level_change"].endswith("-> silver")),
            "total_missing_before": total_missing,
            "total_fields_filled": total_filled,
            "fill_rate": round(total_filled / total_missing, 3) if total_missing else 0.0,
            "timing": timing_summary,
            "llm_usage": dict(usage),
        },
        "items": items,
    }

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main() -> None:
    cfg = get_enricher_settings()
    parser = argparse.ArgumentParser(
        prog="python -m agents.enricher.enrich_sample",
        description="Enrich random Bronze companies (dry-run) and write a JSON report.",
    )
    parser.add_argument("--duckdb", default=cfg.leads_db_path, help="Path to jusoor_levels.duckdb")
    parser.add_argument("--limit", type=int, default=7, help="Number of random Bronze records")
    parser.add_argument("--seed", type=int, default=None, help="Optional RNG seed for reproducibility")
    parser.add_argument(
        "--out",
        default=str(Path(cfg.output_dir) / "bronze_random_sample.json"),
        help="Output JSON file path",
    )
    parser.add_argument(
        "--seen-file",
        default=str(Path(cfg.output_dir) / "seen_bronze_ids.json"),
        help="Tracks previously sampled company IDs so each run gets fresh records",
    )
    parser.add_argument(
        "--reset-seen",
        action="store_true",
        help="Clear the seen IDs tracker before sampling",
    )
    args = parser.parse_args()

    report = enrich_random_bronze(
        duckdb_path=args.duckdb,
        limit=args.limit,
        seed=args.seed,
        out_path=args.out,
        seen_path=args.seen_file,
        reset_seen=args.reset_seen,
    )
    s = report["summary"]
    t = s["timing"]
    print(
        f"\nSaved {s['total']} records (seed={s['seed']}) to {args.out}\n"
        f"Filled: {s['total_fields_filled']}/{s['total_missing_before']} ({s['fill_rate']:.1%}) | "
        f"Promoted: {s['promoted']}/{s['total']} (gold: {s['to_gold']}, silver: {s['to_silver']})\n"
        f"\nTiming Profile:\n"
        f"  Wall: {t['total_wall_seconds']:.2f}s (sampling: {t['sampling_seconds']:.2f}s, enrich: {t['enrich_seconds']:.2f}s)\n"
        f"  Per record: min={t['min_seconds']:.2f}s | p50={t['median_seconds']:.2f}s | "
        f"mean={t['mean_seconds']:.2f}s | p95={t['p95_seconds']:.2f}s | max={t['max_seconds']:.2f}s\n"
        f"  Est. throughput (1 worker): {t['est_records_per_hour']:.0f} records/hr\n"
        f"  By stage:"
    )
    for stage, st in t["by_stage"].items():
        print(f"    - {stage:15s}: {st['seconds']:6.2f}s ({st['pct']:5.1f}%) | calls={st['calls']}")
    if t["slowest_records"]:
        print("  Slowest records:")
        for sr in t["slowest_records"]:
            print(f"    - [{sr['company_id']}] {sr['company_name'][:36]:36s} {sr['seconds']:5.2f}s")


if __name__ == "__main__":
    main()
