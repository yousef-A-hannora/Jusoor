# Evaluation V2

## Run boundaries

The runner is `benchmarks/reliability/run.py`. Evaluation is offline in `benchmarks/reliability/report.py` and `agents/enricher/evaluation/evidence_grading.py`. Production enrichment does not import the review file. Original field scores come from `evaluation/scoring.py`. The label-free activity vocabulary is in `rules/taxonomy.py`.

The baseline is the first pass from `masked_gold_no_guess_20270101_043213`. Original sources, queries, saved extraction cache, immutable result, later retry artifacts and Gold references are archived under `data/enricher/reliability_v2/frozen`. The first ten frozen input jobs must equal the freshly masked jobs. The benchmark strips company keys, URLs, contacts and domain-like substrings in visible names. It sets a fixed six-field mask even for absent references. Only company ID, cleaned name, country, city, Bronze tier and dry-run controls survive. No graph, prior enriched rows or grader data are supplied to the workflow. Each cold arm has separate local caches. Warm deliberately reuses the cold search and extraction cache. No claim is made that third-party engines had cold indexes.

Sampling uses the warehouse read-only, excludes the frozen 100, IDs found in earlier local JSON/JSONL artifacts below 100 MB, known duplicate hosts and repeated display names, and requires a city. A fixed shuffle and marginal balancing cover country, available industry group or format, name-based type, available head count, missing fields, Arabic script and site presence. Unobserved prior exposure outside these files cannot be ruled out. Accessibility is recorded after the run to avoid feeding hidden sites to retrieval. The sample overrepresents some rare groups. It is not a population-weighted estimate.

## Decisions and denominators

* **Reference coverage** divides proposals with a reference by available labels. Precision divides credited proposals by scored proposals. Recall divides credited proposals by available labels. Missing predictions remain in recall. The original scorer and the new scorer are retained side by side. Logical scoring counts one website per company, preferring the website when both references exist.
* **False discoveries** against the reference equal one minus reference precision. This is disagreement, including unresolved cases. Adjudicated FDR is unavailable when decisions remain unreviewed. There is no defined set of confirmed negative candidates for FPR.
* **Unscored** predictions with missing labels are separated into pipeline-verified and unresolved. Independent reviewer verification is a distinct measure. No missing reference is silently converted to an error.
* **Domain outcomes** include EXACT_MATCH, VERIFIED_ALTERNATIVE, HISTORICAL_REFERENCE, WRONG_COMPANY, WRONG_BRANCH, NEEDS_REVIEW and INSUFFICIENT_EVIDENCE. Review entries must bind the company, original reference, scope, decision, independent source, reviewer and date. Only exact and accepted verified alternatives earn credit. Historical status does not establish current ownership. The host funnel still tracks the original reference even when an alternative earns credit.
* **Industries** are scored by supported canonical leaf identity. Proper descendant and ancestor matches are reported separately. Siblings do not earn credit. Semantic agreement here counts canonical plus hierarchical matches. Unknowns remain in the prediction denominator. The optional structured prediction contains an ID, label, raw description, ordinal confidence and evidence IDs. Raw free text remains available for compatibility. No reference is used for classification.
* **Descriptions** retain the old lexical overlap. A bilingual activity dictionary supplies a concept overlap score, with an optional normalized embedding interface for offline comparison. Flagged polarity, different activities, founding-year discrepancies and disallowed entity scope prevent a positive decision. A positive decision also needs source-attributed spans and entity and branch support. A matching name and city are imperfect proxies. Full saved search text is used only where it can be linked to a cited snippet. Absent support is a review case. This deliberately conservative approach misses supported paraphrases. No independent validation set, calibrated threshold, installed multilingual model or cross-encoder was available. No per-field judge call was added.
* **Stage metrics** distinguish search rank, selected host including DNS rejections, fetched page, unique extracted field/value pairs, final proposals, verified website or contacts and actual persistence. The ledger includes competing values. A verified value must match the chosen field. Proposals and Gold eligibility do not establish persistence. Acceptance for nonwebsite fields was not consistently recorded as a separate event. In dry runs no production writer is called.
* **Retrieval** uses best one-based position among returned hits for a company across queries, not the planner score. Old ranks are reconstructed by URL in saved query order. Unranked or absent hosts contribute zero to reciprocal rank and Recall@k. Email-derived domains can contribute discovery and selection without a search rank. A missing candidate is only classified as undiscovered relative to the observed, available results.
* **Accessibility** reports hosts with observed resolver outcomes, requests reaching the page stage, overall successful fetch events, disallowed robots decisions and contact URL attempts. Robots 429 and explicit disallow are distinct. Missing independent contact-page inventories preclude discovery recall. A ledger value detected off-site does not establish that the intended contact page was reached. Unknown intermediate contact stages remain null.
* **Operations** use nearest-rank percentiles, recorded model events including retries, search-action cache hits and actual wall time. Partial token sums are labeled. Missing usage prevents computing true tokens per company. Model cohort membership means at least one extraction response without a provider error. Cohort selection is not causal evidence of model quality.
* **N/A** appears as JSON null or CSV N/A. This includes zero denominators, unmeasured prices and persisted values, unmasked address accuracy, independent Gold and company identity labels, false rejection rates and wrong-branch acceptance without reviewed candidate denominators.

## Execution and recovery

Set `ENRICHER_RELIABILITY_V2` and `ENRICHER_DNS_PREFLIGHT` to opt into the new live workflow. The benchmark sets both programmatically in the cold arm, with zero speculative domains. The legacy workflow remains the default. Independent fixes to identity aggregation, link classification, full-name brand comparison and validation also affect shared code. The original archive preserves the earlier behavior.

Website, social, map, directory and registry search allocations are upper limits of 7, 2, 1, 1 and 1 within the global query budget. Maps, directories and registries are supporting sources. Dedicated registry APIs are not used. Only eligible first-party pages can establish site ownership. Snippets have less weight than verified pages, with same-host and exact-copy deduplication. Named social pages need independent corroboration to verify contacts. The channel weights and name-based qualification are heuristics. Branch conflicts must be reviewed before crossing entity boundaries.

The provider uses a shared session per benchmark process, serialized attempts per provider, capped retries with jitter and cooldown, and optional separate fallback configuration. A model-stage failure retains the job context under `pending`. The job hash and atomic file replacement make retries idempotent within a single run. `--resume` skips completed jobs and loads pending evidence directly without crawling. The store assumes a single scheduler per run. It is not a cross-process lock. Production database exactly-once guarantees were not tested. A cleanup indentation defect in the first live process left successful checkpoints queued. Their successful extraction events were verified and the redundant checkpoints archived separately. The cleanup path was corrected and tested.

## Reproduction from the repository root

Use PowerShell with the existing virtual environment. The offline grader needs only the saved artifacts. Rebuilding the inventory requires the local DuckDB snapshot. Live runs need the configured search service, provider credentials and Internet access. No credentials are included in these instructions.

```powershell
$python = ".venv/Scripts/python.exe"
& $python -m benchmarks.reliability.report
& $python -m pytest tests/enricher tests/evaluation -q
$env:JUSOOR_TEST_PG_DSN = ""
& $python -m tests.test_workflow
```

The collector suite uses its own dependencies and standalone modules. With those dependencies installed, run these offline checks separately. Never supply a production DSN to the test harness.

```powershell
Push-Location agents/collector
$env:PYTHONPATH = "."
foreach ($name in "test_agent","test_collector","test_dynamic_source","test_ingest","test_pipeline") {
    ../../.venv/Scripts/python.exe -m "tests.$name"
}
Pop-Location
```

To run fresh comparisons without overwriting previous evidence, use a new root. Copy the original sample to reproduce D exactly. For a different independent selection, omit the holdout copy and run the sampler once before enrichment. The sampler never replaces an existing manifest.

```powershell
$base = "data/enricher/reliability_v2"
$env:JUSOOR_BENCHMARK_ROOT = "$base/recheck-$([guid]::NewGuid())"
New-Item -ItemType Directory -Path $env:JUSOOR_BENCHMARK_ROOT
Copy-Item "$base/frozen" "$env:JUSOOR_BENCHMARK_ROOT/frozen" -Recurse
Copy-Item "$base/holdout.json" $env:JUSOOR_BENCHMARK_ROOT
& $python -m benchmarks.reliability.sample
docker start deploy-searxng-1
try {
    & $python -X utf8 -u -m benchmarks.reliability.run cold
    & $python -X utf8 -u -m benchmarks.reliability.run warm
    & $python -X utf8 -u -m benchmarks.reliability.run guess
    & $python -X utf8 -u -m benchmarks.reliability.run dns_guess
    & $python -X utf8 -u -m benchmarks.reliability.run holdout --workers 4
    & $python -m benchmarks.reliability.report
} finally {
    docker stop deploy-searxng-1
}
Remove-Item Env:JUSOOR_BENCHMARK_ROOT
```

The container was initially stopped here. Leave an already-running service running. To resume an interrupted arm in its own root, use `python -m benchmarks.reliability.run cold --resume`. To repair a previously saved holdout after display-name masking changes, use `python -m benchmarks.reliability.run holdout --repair-mask` once. The grader checks the mask before accepting a holdout. Fresh runs already use the stricter mask.

For extraction-only recovery after a completed first pass, run `python -m benchmarks.reliability.run cold --extract-only` with the run root selected. It disconnects search, social and fetch tools, checks the page and query histories, and writes separate results under `cold/resumed`. The confirmation used this path.

## Audit files

The output root contains `baseline_metrics.json`, `evaluator_v2_replay_metrics.json`, `improved_metrics.json`, `improved_legacy_metrics.json`, warm and ablation metrics, `company_comparison.csv`, `field_level_comparison.csv`, domain and contact funnels, `candidate_decisions.jsonl` and separate reference review queues. Per-company JSON contains field details, source links, semantic checks, stage metrics and operational measurements. The CSV review queue is not automatically fed back to the agent. Versioned decisions live in `benchmarks/reliability/domain_reviews.json`. The read-only public review captures are kept separately. No review or evaluation metadata is loaded by the live planner.

Run `python -m benchmarks.reliability.bundle` in the original workspace to package reports and raw records separately. For offline replay in a copy of the project, extract the data archive into the benchmark root and use the current project code. The report bundle includes code, the review manifest and separate confirmation results. A second offline replay produced identical hashes for 19 metric and comparison outputs.
