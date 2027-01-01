# Jusoor Enricher engineering report

The changes improve provenance, restrict public website fetching, and gate verified promotions on identity and contact evidence. The controlled Gold 100 comparison found no improvement in website recall or strict field matches. The current implementation is suitable for dry runs and further validation. Hold production rollout until contact and domain disagreements have been independently reviewed and a full-budget run covers the social and pivot paths.

## Root causes and corrections

| Location | Confirmed behavior | Correction and trade-off |
|---|---|---|
| `integrations/search.py`, `workflow/context.py` | Provider URLs entered evidence directly. Abdullah's semantic fields cited a malformed URL without a hostname. Empty upstream failures could be cached. | Resolve wrappers and known relative URLs, keep unresolved diagnostics, and exclude invalid URLs from evidence. Unknown wrappers can reduce recall. |
| `integrations/fetcher.py`, `integrations/transport.py` | HTTP redirects were followed automatically. Relative links used separate handling. | Validate public HTTP destinations and each redirect, connect only to vetted DNS answers, apply robots and pacing, and keep redirect provenance. Browser egress still requires separate network isolation before enabling it in production. |
| `workflow/planner.py`, `workflow/discovery.py` | Queries often reused the same brand form. A recovered contact could terminate discovery before a pivot. | Generate ranked name variants and bounded phone, email, handle and address pivots. Ranked domain probes require ownership checks and default to disabled. |
| `workflow/adaptive.py`, `rules/verification.py`, `runtime/writer.py` | Derived facts could influence identity assessment, and the writer promoted by completeness. Historical Gold 100 recorded 14 of 79 Gold results with zero confidence or missing identity evidence. | Use original facts and independent evidence for identity, retain an evidence ledger, and apply verified promotion separately from the legacy completeness result. Stricter checks can defer legitimate records. |
| `integrations/llm.py`, `workflow/extractor.py` | Provider errors lacked per-call detail, and repeated material could enter the prompt. | Bound attempts and calls, track failures and nullable token counts, reuse configured cooldowns, and consolidate evidence. Replay shows a small increase in total tokens. |
| `evaluation/scoring.py`, `evaluation/reference_fields.py` | The old mask retained address and exposed reference field availability. Token overlap could grant description credit without establishing correctness. | Apply a blind input mask and preserve V1 scoring. V2 reports canonical industry, registered domain, strict contact comparison and description review diagnostics. |

The architecture remains a deterministic planner with SearXNG retrieval, fetch and social adapters, a bounded model extractor, and a writer. New URL and transport rules run at the input boundaries. The evidence ledger and verification policy run before persistence. V1 and V2 score the same saved predictions outside the Enricher. The existing worker already supports bounded concurrency.

## Reproducibility and scope

The frozen baseline is revision `fa36eeb0dca98c746addcd6e7e685cf42883227b`. The working tree was clean at capture. The original source, evaluator, outputs, manifest and inputs are preserved under `data/enricher/baseline-fa36eeb/`. The 100 manifest records match the original snapshot in order and content. The manifest SHA-256 is `769edaf8c8b75a03d0801fc928bbc639b5bcc44fec61ffbe67964278df01ce06`. The generated run manifest records all IDs, hashes, budgets and timestamps.

Both arms received only names, cities and countries with the same six requested fields. The principal condition used one shared live SearXNG query, one page attempt, two workers, and SovereignEG Qwen4-35B-A3B. Identical requests shared recordings. Social and browser were disabled to control external calls. Brave was suspended or rate limited for all 100 first searches. Every search returned results from the remaining engines. The paired replay had full coverage after the expanded run collected four additional follow-ups. Historical replay was sparse, with 486 gaps over 509 query attempts, and was excluded from quality comparisons. The three disclosed cases overlap the main sample and are diagnostics.

## Four experiments

| Arm | Enricher | Evaluator | Matches / predictions / references | Micro precision | Micro recall | Micro F1 |
|---|---|---|---|---:|---:|---:|
| A | Original | V1 | 63 / 222 / 445 | 28.38% | 14.16% | 18.89% |
| B | Revised | V1 | 63 / 222 / 445 | 28.38% | 14.16% | 18.89% |
| C | Original | V2 | 21 / 222 / 444 | 9.46% | 4.73% | 6.31% |
| D | Revised | V2 | 21 / 222 / 444 | 9.46% | 4.73% | 6.31% |

### Enricher revisions under V1

| Metric | Baseline | Improved | Absolute delta | Relative delta |
|---|---:|---:|---:|---:|
| Micro F1 | 18.89% | 18.89% | 0 pp | 0% |
| Official web recall | 6/55 | 6/55 | 0 pp | 0% |
| Strict phone matches | 5/99 | 5/99 | 0 pp | 0% |
| Strict email matches | 3/37 | 3/37 | 0 pp | 0% |

### Enricher revisions under V2

| Metric | Baseline | Improved | Absolute delta | Relative delta |
|---|---:|---:|---:|---:|
| Micro F1 | 6.31% | 6.31% | 0 pp | 0% |
| Strict phone matches | 5/98 | 5/98 | 0 pp | 0% |
| Canonical or raw exact industry | 1/99 | 1/99 | 0 pp | 0% |
| Verified Gold eligibility | 15/100 | 15/100 | 0 pp | 0% |
| Unsafe Gold results | 0/100 | 0/100 | 0 pp | Undefined |

### Evaluator change on identical predictions

| Metric | V1 | V2 | Absolute delta | Relative delta |
|---|---:|---:|---:|---:|
| Micro F1, each arm | 18.89% | 6.31% | −12.58 pp | −66.62% |
| Description matches | 43/100 | 0/100 | −43 pp | −100% |
| Official website precision | 6/9 | 6/9 | 0 pp | 0% |

The entire principal F1 delta comes from scoring. V2 requires exact wording for automatic description credit and retains overlap and review flags. It provides no measured semantic similarity or contradiction rate because a calibrated local model was unavailable. The paired company bootstrap F1 interval was 0 to 0 pp for the Enricher change and −15.41 to −9.83 pp for the evaluator change. These are sample intervals under the recorded conditions.

V1 matches by country were AE 19/110, EG 15/121, KW 24/105 and SA 5/109 in each arm. V2 matches were AE 6/110, EG 6/120, KW 6/105 and SA 3/109. Recovery was 222/445 under V1, abstention 223/445, and reference disagreements 159/222. A disagreement can be a valid alternative. Actual wrong-company acceptance and conventional false positive rates require independent labels. The audit checks format and consistency, and freshness remains unverified. It found 84 unmapped industries, 13 short or truncated descriptions, five email-domain disagreements and two phone-country flags. RichTour's reference phone also failed number validation. No independently validated subset or alternative contact file was available.

## Latency and cost

| Metric | Baseline | Improved | Absolute delta | Relative delta |
|---|---:|---:|---:|---:|
| Replay median | 12.5 ms | 20.5 ms | +8.1 ms | +64.9% |
| Replay P95 | 123.1 ms | 149.7 ms | +26.6 ms | +21.6% |
| Replay throughput | 1,157/min | 923/min | −234/min | −20.2% |
| Search and logical model calls per company | 1 / 1 | 1 / 1 | 0 / 0 | 0% |
| Measured prompt tokens | 46,618 | 46,464 | −154 | −0.33% |
| Measured completion tokens | 62,287 | 63,346 | +1,059 | +1.70% |
| Measured total tokens | 108,905 | 109,810 | +905 | +0.83% |

99 of 100 calls reported usage per arm. One timeout was recorded per arm. Each version attempted 29 page fetches and accepted 15 pages. Page attempts differ from raw HTTP requests, which include robots and redirects. Browser visits were zero by protocol. Live acquisition was asymmetric because the revised arm reused most external responses, so its wall time cannot establish a speedup. No verified provider pricing was available. Dollar cost per company, contact and correct recovery remains unavailable.

## Regressions and ablation

- Abdullah Carpentry reproduced the malformed provenance and unsafe completeness promotion in the historical smoke output. The new unit tests cover dropping malformed sources and blocking Gold at zero identity confidence. The restricted Gold run did not recover the official website.
- RichTour-EG had no website in the restricted run. The planner now supports CamelCase, hyphen and country-suffix variants. The phone reference requires review. The run supplied no evidence that a reformulation found the right website.
- Al-Amanah Al-Khalijia's historical email-to-domain success remains covered by integration fixtures. Its historical industry disagreement compares a business model with a sector. The phone difference remains unadjudicated.
- The two-query model-free condition added six strict matches per version relative to the one-query model-free condition. Relative to the original two-query arm, the revised arm retained 31 matches with 55 predictions instead of 56. Company 140768 lost an unverified phone when the page cap changed the second search. Company 964725 changed phone candidates after deterministic parsing, and neither candidate matched the reference. Neither case justifies replacing reference data.
- Individual component effect sizes remain unavailable. The first-search protocol has no pivot budget, and the expanded arm cannot isolate individual components. Three official domain predictions differed from the references per principal arm. They require independent branch and ownership review before deployment.

## Files, compatibility and rollback

Changes are under `agents/enricher/{integrations,rules,workflow,evaluation,runtime}`, `shared/schemas/enrichment_schemas.py`, `benchmarks/` and the Enricher tests. Added phonenumbers for number parsing and validity, publicsuffix2 for registered domains, and declared idna and requests explicitly. The V1 result fields remain readable. The writer uses the separate verification policy, and existing stored tiers are preserved. A versioned query key avoids reusing old URL normalization outputs. No database migration is needed.

Set `ENRICHER_MAX_DOMAINS` to opt into domain probes and `ENRICHER_MAX_SECONDS`, `ENRICHER_MAX_STALE`, `ENRICHER_MAX_CALLS`, `ENRICHER_RETRIES`, `ENRICHER_MIN_SITE_SCORE` and `ENRICHER_MAX_BROWSER_VISITS` to tune budgets in dry runs. The deadline is checked between actions. Website browser rendering defaults off. Legacy social stealth configuration has no effect. To roll back, run the preserved revision in a separate checkout and retain benchmark artifacts and the original dataset. No deployment or production writes were performed.

## Commands

Run from the repository root with the project virtual environment active. The benchmark paths hold local recordings that can include business contact data. The dashboard displays source domains and action summaries.

```powershell
python -m benchmarks.archive.freeze
python -m pytest -q tests/enricher tests/evaluation
python -m benchmarks.archive.run baseline confirm --model --out artifacts/enricher_benchmark_model
python -m benchmarks.archive.run improved confirm --model --out artifacts/enricher_benchmark_model
python -m benchmarks.archive.report artifacts/enricher_benchmark_model
python -m benchmarks.archive.run baseline confirm --expand --out artifacts/enricher_benchmark_expanded
python -m benchmarks.archive.run improved confirm --expand --out artifacts/enricher_benchmark_expanded
python -m benchmarks.archive.report artifacts/enricher_benchmark_expanded
python -m benchmarks.archive.run baseline confirm
python -m benchmarks.archive.run improved confirm
python -m benchmarks.archive.report artifacts/enricher_benchmark
```

For fresh acquisition, preserve the existing artifact tree and use a fresh workspace with the same frozen benchmark. Run `python -m benchmarks.archive.capture`, then run each baseline and improved command with `live` in place of `confirm`. Acquire the default model-free pair before the model and expanded pairs so they can reuse HTTP recordings. Fresh external responses and timing will vary.

Next priorities are independently adjudicating the competing domains and contacts, building a recorded full-budget development set for isolated pivot ablations, and calibrating multilingual description grading against adjudicated descriptions.
