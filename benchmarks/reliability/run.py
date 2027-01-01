"""Run one isolated arm. Only masked jobs reach the pipeline."""

import argparse
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import local

from agents.enricher.evaluation.scoring import blind_job, score_item
from agents.enricher.factory import build_pipeline, get_enricher_settings
from agents.enricher.workflow.deferred import DeferredStore
from shared.schemas.enrichment_schemas import EnrichmentJob

ROOT = Path(os.environ.get("JUSOOR_BENCHMARK_ROOT", "data/enricher/reliability_v2"))


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def save(path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(obj, ensure_ascii=False, indent=2, default=str), encoding="utf8"
    )
    tmp.replace(path)


def validate(job):
    assert job.dry_run and not job.company_key and not job.source_urls
    assert job.known == {
        k: v for k in ("company_name", "country", "city") if (v := getattr(job, k))
    }
    assert set(job.missing_fields) == {
        "website",
        "domain",
        "industry",
        "phone",
        "email",
        "description",
    }


def resume_extraction(path):
    rows = read(path / "results.json")["records"]
    store = DeferredStore(path / "pending")
    output = path / "resumed"
    output.mkdir(exist_ok=True)
    cfg = get_enricher_settings()
    cfg.output_dir = str(path.resolve())
    cfg.enricher_reliability_v2 = True
    pipe = build_pipeline(dry_run=True)
    # Fail closed if a future planner change ever tries to collect more evidence.
    pipe.search_tool = pipe.fetcher = pipe.social_tool = None
    for index, row in enumerate(rows):
        job = EnrichmentJob.model_validate(row["input"])
        target = output / f"{index}.json"
        if not store.path(job).exists():
            continue
        validate(job)
        original = row["result"]
        result = pipe.enrich(job, resume=True)
        assert result.pages_read == original["pages_read"]
        assert result.queries_used == original["queries_used"]
        assert result.action_trace[-1]["action"] == "extract"
        save(target, dict(input=row["input"], result=result.model_dump()))
        print(
            index,
            original["execution_status"],
            result.execution_status,
            list(result.filled),
            result.seconds,
            flush=True,
        )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "arm", choices=["cold", "warm", "guess", "dns_guess", "holdout", "holdout_sanitized"]
    )
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument(
        "--repair-mask",
        action="store_true",
        help="Re-run changed masked inputs in a fresh cache",
    )
    parser.add_argument(
        "--extract-only",
        action="store_true",
        help="Retry pending extraction without collecting evidence",
    )
    args = parser.parse_args()
    if args.extract_only:
        if args.resume or args.repair_mask:
            parser.error("--extract-only cannot be combined with --resume or --repair-mask")
        return resume_extraction(ROOT / args.arm)
    if args.arm == "holdout_sanitized":
        parser.error("holdout_sanitized requires --extract-only")
    holdout = args.arm == "holdout"
    refs = (
        read(ROOT / "holdout.json")
        if holdout
        else read(ROOT / "frozen/gold_100.json")[:10]
    )
    frozen = read(ROOT / "frozen/results.json")["records"]
    jobs = []
    for i, ref in enumerate(refs):
        job, _ = blind_job(ref, "bronze-hard")
        if not holdout:
            assert job == EnrichmentJob.model_validate(frozen[i]["input"])
        validate(job)
        visible = json.dumps(job.known, ensure_ascii=False).casefold()
        if any(
            ref.get(k) and str(ref[k]).casefold() in visible
            for k in ("domain", "website", "phone", "email")
        ):
            raise ValueError("Identifier in masked input")
        jobs.append(job)
    path = ROOT / args.arm
    original = None
    if args.repair_mask:
        assert holdout
        original = read(path / "results.json")["records"]
        path = ROOT / "holdout_sanitized"
    path.mkdir(exist_ok=args.resume)
    cfg = get_enricher_settings()
    cfg.output_dir = str((ROOT / "cold" if args.arm == "warm" else path).resolve())
    cfg.enricher_reliability_v2 = True
    cfg.enricher_dns_preflight = args.arm != "guess"
    cfg.enricher_max_domains = int(args.arm in ("guess", "dns_guess"))
    if holdout:
        cfg.max_queries_per_lead = 5
    store = DeferredStore(path / "pending")
    # Per-worker transports, one shared quota/circuit per provider.
    state = local()
    session = build_pipeline(dry_run=True).extractor.session

    def run(i):
        job = jobs[i]
        if original and original[i]["input"] == job.model_dump():
            return original[i]
        output = path / f"{i}.json"
        pending = store.path(job).exists()
        if output.exists() and not pending:
            return read(output)
        if not hasattr(state, "pipe"):
            state.pipe = build_pipeline(dry_run=True)
            state.pipe.extractor.session = session
            state.pipe.deferred = store
        result = state.pipe.enrich(job, resume=pending)
        assert cfg.enricher_max_domains or not any(
            t["reason"] == "generated domain" for t in result.action_trace
        )
        _, targets = blind_job(refs[i], "bronze-hard")
        score = score_item(refs[i], targets, "bronze-hard", result)
        row = dict(
            input=job.model_dump(), result=result.model_dump(), score=score.model_dump()
        )
        save(output, row)
        print(
            i, result.execution_status, list(result.filled), result.seconds, flush=True
        )
        return row

    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        rows = list(pool.map(run, range(len(jobs))))
    save(
        path / "results.json",
        dict(
            arm=args.arm,
            elapsed=None
            if args.resume or args.repair_mask
            else round(time.monotonic() - start, 2),
            repair_seconds=round(time.monotonic() - start, 2)
            if args.repair_mask
            else None,
            records=rows,
            max_domains=cfg.enricher_max_domains,
            preflight=cfg.enricher_dns_preflight,
            query_limit=cfg.max_queries_per_lead,
        ),
    )


if __name__ == "__main__":
    main()
