"""Offline checks for the Bronze profiler. No provider credentials required."""

import json
from types import SimpleNamespace

import duckdb
import pytest

from agents.enricher.evaluation import enrich_sample as sample
from agents.enricher.evaluation.scoring import snapshot_gold_duckdb


def test_nested_timing_counts_failed_calls_once(monkeypatch):
    ticks = iter([0, 1, 4, 5, 6, 8])
    monkeypatch.setattr(sample, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    bucket = {}

    def fail():
        raise TimeoutError

    tool = SimpleNamespace(fetch=fail)
    tool.facebook = lambda: tool.fetch()
    for method in ("fetch", "facebook"):
        sample._wrap_timer(tool, method, method, bucket)
    for method in (tool.facebook, tool.fetch):
        with pytest.raises(TimeoutError):
            method()

    stages = sample._format_timing(bucket, 10)
    assert stages["fetch"] == dict(seconds=5, calls=2, mean_ms=2500, pct=50)
    assert stages["facebook"]["seconds"] == 2
    assert stages["other"]["seconds"] == 3
    assert sample._format_timing({}, 0) == {}


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "sample.duckdb"
    with duckdb.connect(str(path)) as db:
        db.execute("CREATE SCHEMA bronze")
        db.execute("CREATE SCHEMA gold")
        db.execute("""
            CREATE TABLE bronze.companies AS
            SELECT i AS company_id, 'key-' || i AS company_key,
                   'Company ' || i AS company_name, cc AS country,
                   NULL AS city, 'packaging' AS industry, NULL AS domain,
                   NULL AS website, NULL AS email, '12345678' AS phone,
                   'Carton manufacturer' AS description, NULL AS address
            FROM (VALUES (1,'EG'), (2,'EG'), (3,'SA'), (4,'KW'), (5,'AE'), (6,'US')) t(i,cc)
        """)
        db.execute("CREATE TABLE gold.companies AS SELECT * FROM bronze.companies")
    return path


def test_sampling_and_stratification(database, tmp_path):
    args = dict(limit=10, seed=42, exclude_ids={2})
    seed, rows = sample.sample_bronze_records(database, **args)
    assert seed == 42
    assert {r["company_id"] for r in rows} == {1, 3, 4, 5}
    assert sample.sample_bronze_records(database, **args) == (seed, rows)
    gold = snapshot_gold_duckdb(database, size=4, seed=42, out_path=tmp_path / "gold.json")
    assert sorted(r["country"] for r in gold) == ["AE", "EG", "KW", "SA"]


def test_snapshot_excludes_blank_gold_fields(database, tmp_path):
    with duckdb.connect(str(database)) as db:
        db.execute("UPDATE gold.companies SET industry = '  ' WHERE company_id = 1")
        db.execute("UPDATE gold.companies SET phone = '' WHERE company_id = 2")
        db.execute("UPDATE gold.companies SET description = '' WHERE company_id = 3")
    rows = snapshot_gold_duckdb(database, size=10, seed=42, out_path=tmp_path / "valid.json")
    assert {r["company_id"] for r in rows} == {4, 5}


def test_profile_report(database, tmp_path, monkeypatch):
    durations = iter([1, 2, 3, 4, 20])

    def enrich(job):
        assert job.dry_run
        pipeline.search_tool.search()
        return SimpleNamespace(
            seconds=next(durations), previous_level="bronze", new_level="bronze",
            status="not_found", identity_confidence=0, queries_used=["query"],
            pages_read=[], filled={}, llm_usage={}, still_missing=job.missing_fields, notes=[],
        )

    pipeline = SimpleNamespace(search_tool=SimpleNamespace(search=lambda: None),
                               fetcher=None, social_tool=None, extractor=None, enrich=enrich)
    monkeypatch.setattr(sample, "build_pipeline", lambda dry_run: pipeline)
    out = tmp_path / "report.json"
    seen = tmp_path / "seen.json"
    seen.write_text("[1,2,3,4,5]")
    args = dict(duckdb_path=database, out_path=out, seen_path=seen)
    report = sample.enrich_random_bronze(seed=42, **args)
    assert json.loads(out.read_text(encoding="utf-8")) == report
    assert seen.read_text() == "[1,2,3,4,5]"
    timing = report["summary"]["timing"]
    assert timing["median_seconds"] == 3
    assert timing["p95_seconds"] == 20
    assert timing["est_records_per_hour"] == 600
    assert [r["seconds"] for r in timing["slowest_records"]] == [20, 4, 3]
    assert timing["by_stage"]["search"]["calls"] == 5
    assert all(i["timings"]["search"]["calls"] == 1 for i in report["items"])

    empty = sample.enrich_random_bronze(**args)["summary"]
    assert empty["total"] == empty["fill_rate"] == 0
    assert empty["timing"]["p95_seconds"] == 0
    assert empty["timing"]["by_stage"] == {}
