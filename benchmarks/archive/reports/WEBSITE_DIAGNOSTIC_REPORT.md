# Gold 100 website discovery diagnostics

The saved revised Enricher run reproduced **6 of 55 website matches (10.91%)**. The largest single loss was retrieval. A nearly equal loss occurred at the ownership gate after retrieval. The investigation used the saved SovereignEG condition, blinded inputs, SearXNG panel, HTTP recordings, action traces and frozen V1 scores. It also replayed the actual search normalization and site nomination methods offline. No provider, model, production behavior, thresholds or references changed.

## Where the 49 misses occurred

| Earliest supported cause | Count | % of misses | % of eligible | Evidence |
|---|---:|---:|---:|---|
| Reference site absent from results and offered sites | 21 | 42.86% | 38.18% | No resolvable reference-domain result or site offer |
| Planner ownership gate | 19 | 38.78% | 34.55% | Site offered with no eligible ownership signal |
| Relevance filter | 3 | 6.12% | 5.45% | All matching URL rows failed title/snippet relevance while passing official-site eligibility |
| Identity rejection of reference-domain page | 3 | 6.12% | 5.45% | Recorded verification score 0.40 and one supporting signal per page |
| Access restrictions | 2 | 4.08% | 3.64% | HTTP 429 for Nafisa Designs and robots exclusion for Pizza by the Metre |
| Earlier accepted site stopped discovery | 1 | 2.04% | 1.82% | Hans Spa accepted the .com site while the .sa reference was second |

The diagnostic label for an identity rejection means the historical run rejected the reference-domain candidate. Independent ownership and reference freshness have not been established. The Hans Spa domains may represent a legitimate alternative or different business. No observed mismatch can be assigned to evaluator equivalence with the supplied evidence.

## Funnel and ranking

The direct-result funnel is 55 eligible → 55 with search results → 33 reference URLs retrieved and normalized → 30 sites offered → 10 selected → 9 fetched → 6 verified, returned and scored correctly. One additional reference site entered via snippet evidence, was selected, and hit a robots exclusion. The CSV provides stage conversions for the direct-result path.

Search Recall@1/3/5/10/20 was **4/22/28/31/33 out of 55**. MRR was **0.275** across all 55, with missing results assigned zero. Eligible Candidate Recall@1/3/5/10/20 was **11/12/12/12/12 out of 55**. Candidate ranking uses ownership priority followed by insertion order. There is no scalar ranking score. Title similarity in the candidate CSV is a diagnostic feature, not a score used by the planner. Direct-result retention was 30/33, selection 10/30, fetching 9/10 and verification 6/9.

The relevance losses were Windostyle (ID 147715, raw rank 4), Alsafrrat (13865, ranks 2 and 4), and Behman (25062, ranks 2 and 6). Makani Beach Club (87867) had city agreement alone. SCIB Paints (121647) and TruKKer (140768) had company-name matches alone. TruKKer also triggered branch review. All three had an eligible brand-domain hint and scored 0.40 against the configured minimum of 0.82.

## Counterfactual limits

- **23 misses already had the reference domain in saved result URLs and never visited it.** A wider ownership gate and review of the relevance filter would expose more candidates to verification. Their eventual recovery is unknown.
- **28 misses reached a reference site through a result URL, an offered site or an observed visit.** These are diagnostic opportunities for work without a new search or model call. This count includes access-restricted pages and a domain competing with an accepted site. It is an opportunity ceiling, not an estimate of recoverable companies.
- **33/55** is the direct saved URL ceiling and **34/55** is the ceiling after including sites offered from snippets. Under the existing ownership gate, perfect initial ordering exposes at most **one** additional reference visit. Raising the visit budget to three or five exposes **zero** additional reference visits under the existing stopping rule. The one second-ranked reference is Hans Spa, where the first site already passed identity verification. The planner also caps initial candidate visits at two.
- The two-query model-free run retrieved one previously absent reference, `acedrarx.com` at rank 10 for company 3181. It still returned six correct domains overall. That comparison is under a different model condition and cannot isolate individual features.
- Brave reported restrictions throughout the panel, but every eligible company had a response with results. **Zero misses are attributable to total search provider failure.** The effect of Brave's absence is unknown. Zero recorded result URLs on the eligible panel were unresolved. The older Abdullah Carpentry smoke trace reported `http:///go/v1/…`, but the missing origin gives no basis for identifying a hidden reference domain in that trace.
- City accuracy, reference freshness, unexecuted query variants, engine-internal cutoffs, browser recovery and results from disabled social discovery are unmeasured. There is no evidence to split the 21 unavailable candidates between weak queries, coverage gaps and upstream cutoff. Input spelling and branch issues require separately sourced adjudication.

## Priorities for the next experiment

| Priority and code | Measured opportunity and ceiling | Cost and effort | Precision risk and validation |
|---|---|---|---|
| 1. Ownership nomination in `workflow/context.py::ownership_hint` and `workflow/planner.py::next_action` | 19 offered but ineligible sites. At most 19 additional reference visits | Medium effort, zero required model tokens, at most one extra page attempt per reviewed row | High if nomination becomes acceptance. Compare visits on saved results and require the same verification bar on blinded cases |
| 2. Query coverage in `workflow/planner.py::next_action` and `integrations/search.py::_search` | 21 absent sites. One newly retrieved in the existing follow-up condition | Medium effort, no required model calls, extra search per tested company | Broad queries can raise unrelated candidates. Measure retrieval and accepted-site precision on a separate blinded panel |
| 3. Relevance review in `rules/identity.py::is_hit_relevant` and `workflow/adaptive.py::_search` | Three dropped domains, at most three additional site nominations | Low effort, zero tokens, no extra search, possible fetches | Moderate to high. Review raw titles and snippets using adjudicated bilingual negatives before any change |
| 4. Identity evidence review in `workflow/adaptive.py::_visit` and `rules/identity.py::verify_identity` | Three rejected reference-domain pages, at most three before independent review | Medium effort, replay requires zero tokens and zero network requests | High for wrong branches. Obtain independent ownership evidence and review exact extracted names and locations |
| 5. Accepted-site arbitration in `workflow/planner.py::next_action` | One competing eligible domain. At most one additional visit | Low to medium effort, no required model call, at most one extra page attempt in this sample | A competing domain may be a legitimate alias or another company. Independently adjudicate the two domains and compare blinded decisions |

Reproduce with `python -m benchmarks.archive.website_diagnostics`. The dashboard and company JSONL contain traces and evidence pointers. The original benchmark remains the source of scores.
