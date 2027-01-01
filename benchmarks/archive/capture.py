"""Shared cold first-search panel. No reference fields, company DB or LLM."""

import json
import time
from datetime import datetime, timezone

import requests

from agents.enricher.workflow.context import CompanyContext
from agents.enricher.workflow.planner import next_action
from benchmarks.archive.freeze import ROOT
from shared.schemas.enrichment_schemas import EnrichmentJob


def capture():
    path = ROOT / "panel"
    path.mkdir(exist_ok=True)
    service = "http://127.0.0.1:8888"
    config = requests.get(service + "/config", timeout=10).json()
    print(config["version"], [e["name"] for e in config["engines"] if e["enabled"]], flush=True)
    failed = 0
    for n, j in enumerate(json.loads((ROOT / "inputs.json").read_text("utf8")), 1):
        dest = path / f"{j['company_id']}.json"
        if dest.exists():
            continue
        job = EnrichmentJob(**j)
        assert job.dry_run and not job.company_key and set(job.known) <= {"company_name", "city", "country"}
        q = next_action(CompanyContext(job), 1, 1, False).target
        start = time.monotonic()
        row = dict(q=q, start=datetime.now(timezone.utc).isoformat(), version=config["version"])
        try:
            r = requests.get(service + "/search", params={"q": q, "format": "json", "pageno": 1}, timeout=20)
            r.raise_for_status()
            payload = r.json()
            row["results"] = [
                {k: hit.get(k) for k in ("url", "title", "content", "engine", "engines")}
                for hit in payload["results"]
            ]
            row["errors"] = payload.get("unresponsive_engines", [])
        except (requests.RequestException, ValueError, KeyError) as e:
            row.update(results=[], errors=[["service", type(e).__name__]])
        row["seconds"] = time.monotonic() - start
        dest.write_text(json.dumps(row, ensure_ascii=False), "utf8")
        failed = failed + 1 if not row["results"] and row["errors"] else 0
        if n % 10 == 0 or failed:
            print(n, len(row["results"]), row["errors"], flush=True)
        if failed >= 5:
            break
        time.sleep(2)


if __name__ == "__main__":
    capture()
