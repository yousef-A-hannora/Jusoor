"""Execute either source tree, injecting only explicitly recorded, masked I/O."""

import argparse
import hashlib
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock, local
from types import SimpleNamespace
from unittest.mock import Mock

from agents.enricher.config import get_enricher_settings
from agents.enricher.integrations.fetcher import PoliteFetcher
from agents.enricher.rules.urls import resolve
from benchmarks.archive.freeze import ROOT


def load(p):
    return json.loads(p.read_text("utf8"))


def dump(p, data):
    p.parent.mkdir(exist_ok=True, parents=True)
    temp = p.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False), "utf8")
    temp.replace(p)


def stamp():
    return datetime.now(timezone.utc).isoformat()


def select_tree(version):
    if version == "baseline":
        for key in list(sys.modules):
            if key.split(".")[0] in {"agents", "shared"}:
                del sys.modules[key]
        sys.path.insert(0, str((ROOT / "source").resolve()))


def run(args):
    cfg = get_enricher_settings()
    key, base, model = cfg.llm_credentials()
    select_tree(args.version)
    from agents.enricher.evaluation.scoring import score_item
    from agents.enricher.integrations.fetcher import FetchedPage
    from agents.enricher.integrations.search import SearxngSearchTool
    from agents.enricher.integrations.social import FacebookLookupTool
    from agents.enricher.workflow.adaptive import AdaptivePipeline
    from agents.enricher.workflow.extractor import LLMFieldExtractor
    from shared.schemas.enrichment_schemas import EnrichmentJob

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    dest = out / args.phase / args.version
    cache = out / "tapes"
    live = args.phase in {"live","refresh"}
    if args.phase=="refresh" and args.model:
        raise ValueError("Model refresh disabled. Use confirm for offline replay.")
    if args.expand:
        assert not args.model
    last = [0.0]
    import requests

    if live and args.model:
        assert base=="https://backend.sovereigneg.com/v1"
        assert key and model == load(ROOT / "dataset_hashes.json")["model"]
    jobs = load(ROOT / "inputs.json")
    record = local()
    guard = Lock()
    fetcher = PoliteFetcher(timeout=6, render_websites=False, site_delay_seconds=2)
    extractor = LLMFieldExtractor(key if live else "offline", base, model)
    session = extractor.session
    if not args.model:
        session.api_key = ""
        model = "disabled"
    if live and args.model:
        from openai import OpenAI

        client = OpenAI(api_key=key, base_url=base, max_retries=0, timeout=18)

    def tape(kind, request, call):
        signature = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
        p = cache / kind / (signature + ".json")
        if args.ownership and kind in {"http", "model"}:
            shared = Path("artifacts/enricher_benchmark_model/tapes") if kind=="model" else Path("artifacts/enricher_benchmark/tapes")
            original = shared / kind / p.name
            p = out.parent / "tapes" / kind / p.name
            if original.exists():
                p = original
        elif kind == "http" and (args.model or args.expand):
            p = Path("artifacts/enricher_benchmark/tapes/http") / p.name
        exists = p.exists()
        start = time.monotonic()
        if exists:
            data = load(p)
        elif not live:
            record.gaps.append([kind, signature])
            data = {"error": "replay_gap"}
        else:
            try:
                data = call()
            except Exception as exc:
                if getattr(exc, "status_code", None) == 429:
                    session.resume_at = time.monotonic() + max(
                        300, int(exc.response.headers.get("retry-after", "300") or 300)
                    )
                data = {"error": type(exc).__name__}
            dump(p, data)
        record.events.append(
            dict(
                kind=kind,
                key=signature,
                cached=exists,
                seconds=time.monotonic() - start,
                error=data.get("error"),
                usage=data.get("usage"),
            )
        )
        return data

    def model_call(**kwargs):
        def invoke():
            response = client.chat.completions.create(**kwargs)
            return dict(
                content=response.choices[0].message.content,
                usage=response.usage.model_dump() if response.usage else None,
            )

        data = tape("model", kwargs, invoke)
        if data.get("error"):
            raise ValueError(data["error"])
        u = data.get("usage")
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=data["content"]))],
            usage=SimpleNamespace(**u) if u else None,
        )

    session.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=model_call)))

    class Pages:
        def fetch(self, url, **kwargs):
            if record.pages >= args.pages:
                return FetchedPage(url, url, 0, error="page_budget")
            record.pages += 1

            def get():
                if not resolve(url).canonical_url:
                    return {"error": "invalid_url"}
                page = fetcher.fetch(url, country=kwargs.get("country"))
                return dict(
                    error=page.error,
                    blocked=page.blocked,
                    status=page.status,
                    final_url=page.final_url,
                    html=page.html,
                            chain=page.redirect_chain, timings=page.timings,
                )

            data = tape("http", [url, kwargs.get("country")], get)
            if data.get("error") or not data.get("html"):
                return FetchedPage(
                    url,
                    data.get("final_url", url),
                    data.get("status", 0),
                    blocked=data.get("blocked", False),
                    error=data.get("error") or "empty",
                )
            from agents.enricher.integrations.fetcher import PoliteFetcher as Parser

            page = Parser._parse(url, data["final_url"], data["html"], kwargs.get("country"))
            if hasattr(page, "redirect_chain"):
                page.redirect_chain = data.get("chain", [])
            return page

    def process(job_data):
        job = EnrichmentJob(**job_data)
        assert job.dry_run and not job.company_key and not job.source_urls
        assert set(job.known) <= {"company_name", "country", "city"}
        cid = str(job.company_id)
        output = dest / (cid + ".json")
        if output.exists():
            return
        if args.model and live and not args.ownership:
            until = time.monotonic() + 180
            while (
                not (Path("artifacts/enricher_benchmark/live") / args.version / output.name).exists()
                and time.monotonic() < until
            ):
                time.sleep(2)
        if args.model and live and args.version == "improved" and not args.ownership:
            deadline = time.monotonic() + 900
            while not (out / "live" / "baseline" / output.name).exists() and time.monotonic() < deadline:
                time.sleep(3)
        waiting = time.monotonic()
        panel = ROOT / "panel" / output.name
        while live and not panel.exists() and time.monotonic() - waiting < 180:
            time.sleep(2)
        if not panel.exists():
            return
        row = load(panel)
        record.pages = 0
        record.gaps = []
        record.events = []
        search = SearxngSearchTool(pause_seconds=0)

        def search_call(url, params, **kwargs):
            if params["q"] != row["q"] and args.expand:

                def lookup():
                    with guard:
                        time.sleep(max(0, 2 - time.monotonic() + last[0]))
                        last[0] = time.monotonic()
                        r = requests.get("http://127.0.0.1:8888/search", params=params, timeout=15)
                        r.raise_for_status()
                        raw = r.json()
                        return dict(
                            results=[
                                {k: i.get(k) for k in ("url", "title", "content", "engine")}
                                for i in raw["results"]
                            ],
                            unresponsive_engines=raw.get("unresponsive_engines", []),
                        )

                data = tape("search2", params, lookup)
                if data.get("error"):
                    raise ValueError(data["error"])
                record.events[-1]["error"] = data["unresponsive_engines"]
                response = Mock()
                response.json.return_value = data
                return response
            if params["q"] != row["q"]:
                record.gaps.append(["search", params["q"]])
                raise ValueError("unrecorded query")
            response = Mock()
            response.json.return_value = {"results": row["results"], "unresponsive_engines": row["errors"]}
            record.events.append(
                dict(kind="search", seconds=row["seconds"], cached=True, error=row["errors"])
            )
            return response

        search.http.get = search_call
        pages = Pages()
        pipeline = AdaptivePipeline(
            search_tool=search,
            fetcher=pages,
            social_tool=FacebookLookupTool(search, pages, enabled=False),
            extractor=extractor,
            max_queries_per_lead=2 if args.expand else 1,
            max_pages_per_site=args.pages,
            **({"exploratory_limit": args.pages} if args.ownership else {}),
        )
        start = stamp()
        start_time = time.monotonic()
        result = pipeline.enrich(job)
        dump(
            output,
            dict(
                start=start,
                stop=stamp(),
                seconds=time.monotonic() - start_time,
                result=result.model_dump(),
                gaps=record.gaps,
                events=record.events,
                panel_error=bool(row["errors"] and not row["results"]),
            ),
        )

    start = stamp()
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(process, jobs))
    files = [dest / f"{j['company_id']}.json" for j in jobs]
    print(args.version, args.phase, sum(p.exists() for p in files), flush=True)
    dump(dest / "timing.json", dict(start=start, end=stamp(), model=model, workers=2))
    if all(p.exists() for p in files):
        select_tree("baseline")
        from agents.enricher.evaluation.scoring import score_item

        # Labels enter scope only after all predictions are saved.
        truth = load(ROOT / "gold_100.json")
        scores = []
        from shared.schemas.enrichment_schemas import EnrichmentResult

        for r, p in zip(truth, files):
            masked = [k for k in jobs[0]["missing_fields"] if r.get(k)]
            scores.append(
                score_item(r, masked, "bronze-hard", EnrichmentResult(**load(p)["result"])).model_dump()
            )
        dump(dest / "scores.json", scores)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("version", choices=["baseline", "improved"])
    parser.add_argument("phase", choices=["live", "replay", "verify","refresh","confirm"])
    parser.add_argument("--out", default="artifacts/enricher_benchmark")
    parser.add_argument("--expand", action="store_true")
    parser.add_argument("--model", action="store_true")
    parser.add_argument("--ownership", action="store_true")
    parser.add_argument("--pages", type=int, choices=(1,3,5), default=1)
    run(parser.parse_args())
