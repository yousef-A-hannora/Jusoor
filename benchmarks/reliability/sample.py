"""Freeze an independent, stratified sample before any holdout enrichment."""

import csv
import random
import re
from collections import Counter

import duckdb

from agents.enricher.rules.normalize import normalize_domain
from agents.enricher.rules.quality import qualify
from agents.enricher.rules.taxonomy import classify
from benchmarks.reliability.run import ROOT, read, save


def family(s):
    if not s or not s.strip():
        return "blank"
    if ">" in s:
        return "path"
    if "=" in s:
        return "tag"
    if re.fullmatch(r"[a-z0-9_]+", s):
        return "identifier_or_word"
    return "text"


def main():
    db = duckdb.connect("data/jusoor_levels.duckdb", read_only=True)
    with (ROOT / "industry_inventory.csv").open(
        "w", newline="", encoding="utf-8-sig"
    ) as f:
        writer = csv.writer(f)
        writer.writerow(["tier", "industry", "frequency", "format", "canonical_id"])
        for tier in ("bronze", "silver", "gold"):
            labels = db.sql(
                f"select industry,count(*) from {tier}.companies group by industry order by 1"
            ).fetchall()
            counts = Counter()
            for label, n in labels:
                writer.writerow([tier, label, n, family(label), classify(label)])
                counts[family(label)] += n
            print(tier, len(labels), counts)
    if (ROOT / "holdout.json").exists():
        return
    prior = read(ROOT / "frozen/gold_100.json")
    seen = {x["company_id"] for x in prior}
    for path in ROOT.parent.rglob("*.json*"):
        if ROOT in path.parents or path.suffix not in (".json", ".jsonl"):
            continue
        if path.stat().st_size < 100_000_000:
            seen.update(
                map(
                    int,
                    re.findall(
                        r'"company_id"\s*:\s*"?(\d+)',
                        path.read_text(encoding="utf8", errors="ignore"),
                    ),
                )
            )
    cursor = db.execute("""select company_id,company_name,country,city,industry,phone,email,website,domain,
                            description,address,head_count from gold.companies order by company_id""")
    columns = [c[0] for c in cursor.description]
    rows = [dict(zip(columns, r)) for r in cursor.fetchall()]
    seen_domains = {
        normalize_domain(r["domain"] or r["website"])
        for r in rows
        if r["company_id"] in seen
    }
    seen_names = {r["company_name"].casefold() for r in rows if r["company_id"] in seen}
    pool = []
    random.Random(83714).shuffle(rows)
    for r in rows:
        host = normalize_domain(r["domain"] or r["website"])
        if (
            not r["city"]
            or r["company_id"] in seen
            or (host and host in seen_domains)
            or r["company_name"].casefold() in seen_names
        ):
            continue
        if host:
            seen_domains.add(host)
        seen_names.add(r["company_name"].casefold())
        strata = (
            r["country"],
            classify(r["industry"]) or family(r["industry"]),
            qualify(r["company_name"])["entity_type"],
            r["head_count"] or "unknown",
            ",".join(
                k
                for k in ("website", "industry", "email", "phone", "description")
                if not r[k]
            ),
            "Arabic" if re.search("[\u0600-\u06ff]", r["company_name"]) else "Latin",
            bool(host),
        )
        pool.append((strata, r))
    counts = Counter()
    selected = []
    print("available", len(pool))
    for _ in range(100):
        choice = min(
            pool, key=lambda pair: sum(counts[i, x] for i, x in enumerate(pair[0]))
        )
        pool.remove(choice)
        counts.update(enumerate(choice[0]))
        selected.append(choice[1])
    save(ROOT / "holdout.json", selected)
    save(ROOT / "strata.json", {str(k): v for k, v in sorted(counts.items(), key=str)})
    print(Counter(r["country"] for r in selected))


if __name__ == "__main__":
    main()
