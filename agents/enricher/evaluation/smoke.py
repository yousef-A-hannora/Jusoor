"""Three read-only website discovery checks against a frozen Gold sample."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from agents.enricher.evaluation.scoring import blind_job, score_item
from agents.enricher.factory import build_pipeline
from agents.enricher.integrations.fetcher import FetchedPage
from agents.enricher.integrations.search import SearchHit, SearchResponse
from agents.enricher.integrations.social import FacebookLookupTool
from agents.enricher.rules.normalize import normalize_domain
from agents.enricher.rules.sources import is_official_candidate
from agents.enricher.workflow.adaptive import AdaptivePipeline
from agents.enricher.workflow.extractor import LLMFieldExtractor


class RecordedEvidence:
    """Only replay exact queries and URLs. No network fallback or saved predictions."""

    def __init__(self, directory, cases):
        self.cache = directory / "query_cache.sqlite"
        if not self.cache.is_file():
            raise ValueError(f"Missing replay cache: {self.cache}")
        self.pages = {}
        self.misses = []
        for row in cases:
            path = directory / f"{int(row['company_id'])}.evidence.json"
            if path.is_file():
                for page in json.loads(path.read_text(encoding="utf-8")):
                    self.pages[page["url"]] = page

    def search(self, query):
        with closing(sqlite3.connect(self.cache.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT results_json FROM query_cache WHERE query = ? ORDER BY fetched_at DESC LIMIT 1",
                             (query,)).fetchone()
        if not row:
            self.misses.append(query)
        hits = [SearchHit(**hit) for hit in json.loads(row[0])] if row else []
        return SearchResponse(query=query, hits=hits, cached=True)

    def fetch(self, url, **kwargs):
        if url in self.pages:
            return FetchedPage(**self.pages[url])
        self.misses.append(url)
        return FetchedPage(url=url, final_url=url, status=0, error="not_recorded")


def select_cases(records):
    """Keep snapshot order and exclude duplicate sites and incomplete references."""
    cases = []
    seen = set()
    for record in records:
        website = record.get("website") or ""
        domain = normalize_domain(website)
        if not domain or domain in seen or not is_official_candidate(website):
            continue
        if not all(str(record.get(k) or "").strip() for k in
                   ("company_name", "city", "country", "industry", "description")):
            continue
        if not any(str(record.get(k) or "").strip() for k in ("phone", "email")):
            continue
        if domain in record["company_name"].lower():
            continue
        seen.add(domain)
        cases.append(record)
        if len(cases) == 3:
            return cases
    raise ValueError("Need three distinct Gold companies with known websites, cities and contacts.")


def run_smoke(snapshot: Path, out_dir: Path, *, replay: Path | None = None) -> bool:
    cases = select_cases(json.loads(snapshot.read_text(encoding="utf-8")))
    run = out_dir / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    run.mkdir(parents=True)
    recorded = RecordedEvidence(replay, cases) if replay else None
    if recorded:
        pipeline = AdaptivePipeline(
            search_tool=recorded, fetcher=recorded,
            social_tool=FacebookLookupTool(recorded, recorded, enabled=False),
            extractor=LLMFieldExtractor("", None, "offline"),
        )
        print("Offline replay using saved search hits and pages. Social and LLM disabled.")
    else:
        pipeline = build_pipeline(dry_run=True)
        # Exercise live discovery on every invocation, even for a previously seen query.
        pipeline.search_tool.cache = None
        pipeline.extractor.session.cache_path = None
    results = []
    print(f"Report directory: {run}", flush=True)
    for index, record in enumerate(cases, 1):
        job, masked = blind_job(record, "bronze-hard")
        # This smoke check requests only the two website outputs. All other labels stay hidden.
        job.missing_fields = masked = ["website", "domain"]
        job.company_key = ""
        job.known = {key: record[key] for key in ("company_name", "country", "city")}
        if recorded:
            recorded.misses.clear()
        print(f"[{index}/3] Company {job.company_id} ({job.country})", flush=True)
        result = pipeline.enrich(job)
        score = score_item(record, masked, "bronze-hard", result)
        website = score.field_scores["website"]
        outcome = "match" if website["match"] else "different" if website["recovered"] else "missing"
        if "search_unavailable" in result.notes:
            outcome = "search unavailable"
        if recorded and recorded.misses:
            print(f"  Replay gaps: {len(recorded.misses)} unrecorded queries or pages")
        print(f"  {outcome} | expected {normalize_domain(record['website'])} | "
              f"found {normalize_domain(website['pred']) or '-'} | bronze -> {result.new_level} | "
              f"{len(result.queries_used)} queries | {result.seconds:.1f}s", flush=True)
        results.append({"input": job.model_dump(), "outcome": outcome,
                        "replay": str(replay) if replay else None,
                        "replay_gaps": list(recorded.misses) if recorded else [],
                        "result": result.model_dump(), "score": score.model_dump()})
        (run / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    matches = sum(item["outcome"] == "match" for item in results)
    print(f"Website matches: {matches}/3")
    return matches == 3
