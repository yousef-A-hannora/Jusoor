"""Evaluation only. Live public probes and blinded retrieval, with resumable recordings."""

import argparse
import hashlib
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import requests

from agents.enricher.evaluation.reference_fields import web
from agents.enricher.integrations.fetcher import PoliteFetcher
from agents.enricher.integrations.social import transliterate_en_to_ar
from agents.enricher.integrations.transport import bounded_lookup, public_session
from agents.enricher.rules.identity import is_hit_relevant, mentions_city, score_name_similarity
from agents.enricher.rules.sources import COUNTRY_NAMES
from agents.enricher.rules.urls import resolve
from agents.enricher.workflow.discovery import forms, MARKETS
from benchmarks.archive.freeze import ROOT
from benchmarks.archive.run import dump, load

OUT = Path("artifacts/recovery_audit")
S = "http://127.0.0.1:8888"
ROMAN = dict(
    zip(
        "ابتثجحخدذرزسشصضطظعغفقكلمنهويءة",
        "a b t th j h kh d dh r z s sh s d t z a gh f q k l m n h w y a a".split(),
    )
)


def english_variant(name, normalized):
    """Mechanical spelling probe. It does not claim to know a company's trading name."""
    if re.search(r"[\u0600-\u06ff]", name):
        value = "".join(ROMAN.get(c, c) for c in normalized)
        return value if re.search("[a-z]", value) else ""
    value = re.sub(r"([a-z])\1+", r"\1", normalized, flags=re.I)
    return value if value.casefold() != name.casefold() else ""


def queries(job, original):
    country = job["country"]
    city = job["city"] or ""
    name, _, _, normalized = forms(job["company_name"], country)
    market = COUNTRY_NAMES.get(country, country)
    local_market = MARKETS.get(country, (market, ""))[0]
    arabic = bool(re.search(r"[\u0600-\u06ff]", name))
    arabic_alias = name if arabic else transliterate_en_to_ar(normalized)
    variants = {
        "A": name,
        "B": f"{name} {market}",
        "C": f"{name} {city} {market}",
        "D": f'"{name}"',
        "E": normalized,
        "F": f"{name} official website",
        "G": f"{arabic_alias} {city if re.search(r'[\u0600-\u06ff]', city) else ''} {local_market}"
        if arabic_alias
        else "",
        "H": english_variant(name, normalized),
        "I": original,
    }
    return {k: " ".join(v.split()) for k, v in variants.items() if v.strip()}


def search(only_missing_variants=False):
    # Eligibility is loaded as IDs only, before execution. Query construction sees masked inputs.
    ids = {
        r["company_id"] for r in load(Path("artifacts/website_diagnostics/dashboard_data.json"))["companies"]
    }
    jobs = [j for j in load(ROOT / "inputs.json") if j["company_id"] in ids]
    config = requests.get(S + "/config", timeout=10).json()
    dump(
        OUT / "search_config.json",
        {
            "version": config["version"],
            "engines": config["engines"],
            "captured_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    manifest = {}
    for job in jobs:
        assert (
            not job["company_key"]
            and not job["source_urls"]
            and set(job["known"]) <= {"company_name", "city", "country"}
        )
        cid = job["company_id"]
        saved = load(ROOT / "panel" / f"{cid}.json")
        manifest[cid] = queries(job, saved["q"])
    dump(OUT / "query_manifest.json", manifest)
    pending = {}
    for cid, group in manifest.items():
        saved = load(ROOT / "panel" / f"{cid}.json")
        for q in dict.fromkeys(
            [group["H"]]
            if only_missing_variants and "H" in group
            else []
            if only_missing_variants
            else group.values()
        ):
            path = search_path(q)
            if path.exists():
                continue
            if q == saved["q"]:
                dump(path, dict(saved, source="original_panel"))
                continue
            pending.setdefault(q, path)
    pending = [(q, path) for q, path in pending.items() if not path.exists()]
    consecutive = 0
    # Never start requests closer than two seconds apart. Bound overlap to two
    # requests and leave engine suspensions entirely under SearXNG's control.
    with ThreadPoolExecutor(max_workers=2) as pool:
        inflight = []
        last = 0.0
        for i, (q, path) in enumerate(pending, 1):
            if len(inflight) == 2:
                failed = inflight.pop(0).result()
                consecutive = consecutive + 1 if failed else 0
                if consecutive >= 5:
                    print("Stopped after five consecutive empty error responses", flush=True)
                    return
            time.sleep(max(0, 2 - (time.monotonic() - last)))
            last = time.monotonic()
            inflight.append(pool.submit(capture_query, q, path))
            if i % 15 == 0 or i == len(pending):
                print(f"Dispatched {i}/{len(pending)} remaining queries", flush=True)


def capture_query(q, path):
    start = time.monotonic()
    row = dict(q=q, source="live", start=datetime.now(timezone.utc).isoformat())
    try:
        response = requests.get(S + "/search", params={"q": q, "format": "json", "pageno": 1}, timeout=16)
        response.raise_for_status()
        payload = response.json()
        row.update(
            results=[
                {k: h.get(k) for k in ("url", "title", "content", "engine", "engines", "positions")}
                for h in payload["results"]
            ],
            errors=payload.get("unresponsive_engines", []),
            reported_total=payload.get("number_of_results"),
        )
    except (requests.RequestException, ValueError, KeyError) as exc:
        row.update(results=[], errors=[["service", type(exc).__name__]])
    row["seconds"] = time.monotonic() - start
    dump(path, row)
    return bool(row["errors"] and not row["results"])


def search_path(q):
    return OUT / "search" / (hashlib.sha256(q.encode()).hexdigest() + ".json")


def health():
    refs = [r for r in load(ROOT / "gold_100.json") if r.get("website")]
    fetcher = PoliteFetcher(timeout=7, render_websites=False, site_delay_seconds=2)

    def probe(ref):
        path = OUT / "health" / f"{ref['company_id']}.json"
        if path.exists():
            return
        raw = ref["website"]
        url = resolve(raw if "://" in raw else "https://" + raw).canonical_url
        row = dict(
            company_id=ref["company_id"],
            reference=raw,
            name=ref["company_name"],
            country=ref["country"],
            timestamp=datetime.now(timezone.utc).isoformat(),
            probes=[],
        )
        if not url:
            dump(path, dict(row, status="QUESTIONABLE_REFERENCE", reason="Invalid reference URL syntax"))
            return
        parts = urlsplit(url)
        try:
            ips = bounded_lookup(parts.hostname, 443)
            row["dns"] = sorted(set(a[4][0] for a in ips))
        except OSError as exc:
            dump(path, dict(row, status="DNS_UNRESOLVED", reason=f"{type(exc).__name__}: {exc}"))
            return
        for scheme in ("https", "http"):
            target = parts._replace(scheme=scheme).geturl()
            page = fetcher.fetch(target, country=ref["country"])
            org = page.structured.get("company_name") or ""
            title = page.meta.get("title") or page.meta.get("og:title") or ""
            relevant = is_hit_relevant(ref["company_name"], org or title, page.text[:1000])
            score = max(
                score_name_similarity(ref["company_name"], org),
                score_name_similarity(ref["company_name"], title),
            )
            city = bool(ref.get("city") and mentions_city(ref["city"], page.text))
            parked = bool(
                re.search(
                    r"domain (?:is )?for sale|buy this domain|domain parking|parked domain",
                    page.text[:1800],
                    re.I,
                )
            )
            row["probes"].append(
                dict(
                    url=target,
                    status=page.status,
                    error=page.error,
                    blocked=page.blocked,
                    final_url=page.final_url,
                    registered_domain=web(page.final_url),
                    chain=page.redirect_chain,
                    title=title,
                    organization=org,
                    city_mentioned=city,
                    name_similarity=score,
                    relevant=relevant,
                    parked=parked,
                    visible_chars=len(page.text),
                    possible_js_shell=bool(len(page.text) < 180 and "<script" in page.html.lower()),
                    preview=page.text[:350],
                    timing=page.timings,
                )
            )
            if page.blocked or page.status in (401, 403, 429):
                break  # Do not switch protocol to get around a denial.
        good = [p for p in row["probes"] if p["status"] == 200 and not p["error"]]
        if good:
            best = max(good, key=lambda p: (not p["parked"], p["relevant"], p["name_similarity"]))
            changed = best["registered_domain"] != web(url)
            verified = (
                best["name_similarity"] >= 75
                and best["relevant"]
                and (best["city_mentioned"] or bool(best["organization"]))
            )
            status = (
                "PARKED_DOMAIN"
                if best["parked"]
                else ("REDIRECTED_SAME_BUSINESS" if changed else "ACTIVE_AND_RELEVANT")
                if verified
                else "INCONCLUSIVE"
                if changed
                else "ACTIVE_BUT_UNVERIFIED"
            )
        elif any(p["blocked"] for p in row["probes"]):
            status = "ACCESS_RESTRICTED"
        else:
            status = "HTTP_UNAVAILABLE"
        dump(path, dict(row, status=status))

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(probe, refs))
    print("Health", len(list((OUT / "health").glob("*.json"))), flush=True)


def robots_diagnostics():
    """Inspect only policy files for the two historical robots-gate stops."""
    import csv

    ownership = OUT.parent / "website_ownership"
    with (ownership / "blocked_19.csv").open(encoding="utf-8-sig") as handle:
        cases = [
            r
            for r in csv.DictReader(handle)
            if r["arm"] == "D" and "robots.txt" in r["fetch_error"] and r["classification"] == "Fetch failed"
        ]
    session = public_session()
    agent = PoliteFetcher().user_agent
    for case in cases:
        cid = case["company_id"]
        saved = load(ownership / "P5/live/improved" / f"{cid}.json")
        event = [e for e in saved["events"] if e["kind"] == "http"][int(case["visit_order"]) - 1]
        page = load(ownership / "tapes/http" / (event["key"] + ".json"))
        target = page["final_url"]
        u = urlsplit(target)
        origin = f"{u.scheme}://{u.netloc}/robots.txt"
        record = dict(company_id=int(cid), target=target, robots_url=origin)
        try:
            with session.get(
                origin, headers={"User-Agent": agent}, timeout=5, allow_redirects=False, stream=True
            ) as resp:
                record.update(status=resp.status_code, location=resp.headers.get("Location"))
                if resp.status_code == 200:
                    body = bytearray()
                    for chunk in resp.iter_content(8192):
                        body.extend(chunk)
                        if len(body) > 512_000:
                            break
                    if len(body) <= 512_000:
                        parser = RobotFileParser()
                        parser.parse(body.decode("utf8", errors="replace").splitlines())
                        record["allowed_for_user_agent"] = parser.can_fetch(agent, target)
        except requests.RequestException as exc:
            record["error"] = f"{type(exc).__name__}: {exc}"
        dump(OUT / "robots" / f"{cid}.json", record)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("search", "health", "variants", "robots"))
    {"search": search, "health": health, "variants": lambda: search(True), "robots": robots_diagnostics}[
        parser.parse_args().mode
    ]()
