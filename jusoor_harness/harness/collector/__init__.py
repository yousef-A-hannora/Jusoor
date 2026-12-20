"""
Collector v2: an always-on crawler for one small VPS.
Design: docs/superpowers/specs/2026-12-19-collector-v2-design.md

    discovery  -> crawl.sites / crawl.frontier (PostgreSQL)
    supervisor -> workers sized by free memory (HTTP first, honest browser for JavaScript pages)
    workers    -> structured data + site rules -> staging.records
    pipeline   -> clean, deduplicate, level -> core.companies (gold / silver / bronze views)

Run: python -m harness.collector -h
"""
