# Jusoor masked benchmark comparison

**Keep the new workflow opt-in.** The rerun recovered more matching fields, including two previously missed websites. Contact precision against the frozen references fell. The independent sample exposes much lower recovery than the ten regression records.

## Same ten companies, same 53 labels

The delta compares C with B under the same V2 grading rules. Percent deltas are percentage points. A and B use identical saved predictions and execution measurements. Differences between live runs also include search and provider variability.

| Metric | Baseline | Evaluator V2 Only | Improved Enricher | Delta |
|---|---:|---:|---:|---:|
| Scored predictions | 22 | 22 | 32 | +10 |
| Matches | 10 | 8 | 16 | +8 |
| Field coverage | 41.51% | 41.51% | 60.38% | +18.87 |
| Reference precision | 45.45% | 36.36% | 50.00% | +13.64 |
| Reference recall | 18.87% | 15.09% | 30.19% | +15.10 |
| Logical matches, website counted once | 10/44 | 7/44 | 13/44 | +6 |
| Logical website matches | 0/9 | 1/9 | 3/9 | +2 |
| Industry matches | 0/8 | 2/8 | 3/9 | +1 |
| Description matches | 6/8 | 0/8 | 1/8 | +1 |
| Phone matches | 3/3 | 3/3 | 4/7 | +1 |
| Email matches | 1/1 | 1/1 | 2/2 | +1 |
| Contact reference precision | 100% | 100% | 66.67% | −33.33 |
| Contact reference recall | 26.67% | 26.67% | 40.00% | +13.33 |
| Verified contacts matching reference | 1/1 | 1/1 | 3/5 | +2 matches |
| Companies with verified contacts | 1 | 1 | 3 | +2 |
| Company identities verified | 1 | 1 | 3 | +2 |
| Company identities rejected | 5 | 5 | 0 | −5 |
| Gold eligible | 1 | 1 | 2 | +1 |
| All six values proposed | 0 | 0 | 1 | +1 |
| Reference host discovered | 5/9 | 5/9 | 7/9 | +2 |
| Reference host selected, including DNS | 4/9 | 4/9 | 6/9 | +2 |
| Search Recall@1 / @3 / @5 | 0 / 5 / 5 of 9 | 0 / 5 / 5 of 9 | 0 / 4 / 4 of 9 | 0 / −1 / −1 |
| Search MRR | 0.278 | 0.278 | 0.241 | −0.037 |
| Accessible pages per attempt | 86.67% | 86.67% | 76.47% | −10.20 |
| Queries per company | 8.1 | 8.1 | 9.8 | +1.7 |
| Page attempts per company | 1.5 | 1.5 | 1.7 | +0.2 |
| Model calls per company | 1.8 | 1.8 | 1.2 | −0.6 |
| Provider request failures | 8/18 | 8/18 | 1/12 | −36.11 pp |
| Retry attempts | 5 | 5 | 1 | −4 |
| Degraded jobs | 4 | 4 | 1 | −3 |
| Provider-error jobs | 1 | 1 | 0 | −1 |
| P50 job seconds | 22.420 | 22.420 | 24.812 | +2.392 |
| P95 job seconds | 62.863 | 62.863 | 48.101 | −14.762 |
| Wall seconds | 146.74 | 146.74 | 101.26 | −45.48 |
| Reported tokens, incomplete | 11,115 | 11,115 | 15,469 | +4,354 |
| Monetary cost | N/A | N/A | N/A | N/A |

**Unchanged grader cross-check.** Applying the original grader to C gives 14/32 precision (43.75%) and 14/53 recall (26.42%). That is four more matches and 1.70 points lower precision than A. The two new exact websites count twice under this convention. See `improved_legacy_metrics.json`. The 50% V2 precision should not be attributed solely to enrichment.

**Why replay lost two matches.** V2 added two canonical industry matches and two correlated fields for one reviewed alternate site. It withheld six lexical description matches. Six of eight had compatible activity in the replay, but none passed the combined entity and grounding gates. Unsupported or unobservable is a review outcome. It does not prove a description false. Two further industry labels matched a parent or child in B and one in C. Neither counts as exact.

## Contact risk

| Company | Frozen phone | Cold proposal | Evidence and disposition |
|---|---|---|---|
| Al-Amanah | +96524928133 | +96599693849 | Pipeline verified. Maps and the company site agree. Multiple public lines exist. Preserve the discrepancy. |
| Nafisa Designs | +96525723815 | +96567725075 | Directory and product snippets agree. No direct page verification. Keep as a proposal. |
| Flash Cloud | +971562236746 | +971557761315 | Pipeline verified. Both numbers occur on public pages. The reference number was detected but another number won. The domain review grants no phone credit. |

The two verified mismatches lower strict verified contact precision to 60%. The other three correct phone proposals from non-website sources remain unverified. There is no adjudicated negative set for an FPR. Reference disagreement includes unresolved alternatives.

## Live ablation and cache

The controlled arms keep the new planner fixed and vary one speculative host per eligible record and DNS preflight. The historical baseline already disabled guessing. Its different planner precludes using it as the guessing-on control.

| Strategy | Guesses | Guess page attempts | Total attempts | Verified contacts | Verified reference contacts | Credited sites | Seconds |
|---|---:|---:|---:|---:|---:|---:|---:|
| Guessing, transport DNS only | 4 | 4 | 21 | 5 | 3 | 3 | 84.25 |
| Guessing, preflight | 4 | 0 | 17 | 5 | 3 | 3 | 103.65 |
| C cold, preflight, guessing off | 0 | 0 | 17 | 5 | 3 | 3 | 101.26 |
| C warm, same flags | 0 | 0 | 17 | 5 | 3 | 3 | 16.45 |

All arms issued 98 logical queries. Cold query-cache hit rate was zero, warm was 100%. Warm reused search and extraction caches with live page access. It proposed 34 scored values with 16 matches. The live holdout overlapped some runs. These single runs cannot isolate latency effects or establish a population-level guessing rate.

## D · Independent masked sample

The 100 records comprise 47 AE, 28 SA, 14 EG and 11 KW. There were 35 Arabic-script names, 3 explicitly labeled branches, 52 unknown entity types and 4 known head counts. The five-query cap and stratified selection differ from C. No threshold was learned from D.

| Measurement | Result |
|---|---:|
| Scored field coverage | 208/435 (47.82%) |
| Reference precision and recall | 46/208 (22.12%) and 46/435 (10.57%) |
| Contact precision and recall | 23/31 (74.19%) and 23/132 (17.42%) |
| Pipeline-verified contacts | 15, of which 7/10 scored matched and 5 were unscored |
| Accepted website identities | 8, of which 1/3 scored matched and 5 were unscored |
| Gold eligible / all six proposed | 7 / 7 |
| Unscored additional fields | 26, including 15 pipeline-verified and 11 unresolved |
| Provider errors | 0/103 calls |
| P50 / P95 seconds | 16.872 / 24.008 |
| Tokens per company | 1,175.45 |
| Query-budget stops | 93/100 |

A leakage check found a domain in one display name. After removing identifiers independently of reference labels, only index 55 changed. It was rerun cold and replaced for scoring. The original 100 took 440.82 seconds, followed by 15.20 seconds for the isolated correction. A single clean wall time is unavailable. The corrected file is `holdout_sanitized/results.json`. The earlier holdout file is retained for audit only.

Of 57 reference hosts, 19 were accessible in the run, 3 failed after selection and 35 were not attempted. Accessibility was post-stratified to avoid preloading reference hosts. The two unresolved scored alternatives involve Hadi Clinic and Murdoch University Dubai. Neither receives automatic credit. Review `holdout_review.csv` before relying on the new values.

## Final cold confirmation

A separate run on the same ten masked inputs after validation fixes produced **15/29 V2 matches** (51.72% precision, 28.30% recall, 54.72% coverage). The legacy grader credited 12/29. Al-Amanah and Kids First Group again matched their exact reference sites. Flash Cloud’s alternative contact page had a read timeout, so the site and email were unavailable in this run. Contact proposals matched 5/8 references among predictions. Three contacts were pipeline verified, of which two matched. Two identities were verified, two were Gold eligible and one record had all six proposals.

The confirmation took 136.49 seconds, with three timeouts in 13 provider requests. THTC returned provider_error after two timeouts. An isolated checkpoint resume with the search, fetch and social tools disconnected restored industry and description in 47.823 seconds. This attempt recorded another model timeout, then a successful retry. It made zero search requests and zero page attempts. The recovered proposals were kept outside the confirmation metrics in `confirmation/cold/resumed/3.json`. All pending confirmation checkpoints cleared. No retry result supersedes a first-pass score.

## Validation

222 pytest cases passed, including 32 new offline cases. The workflow script and five collector scripts passed separately in offline mode. Their database checks were disabled. Root-level pytest discovery encounters standalone scripts that exit at import, so use the commands in the [benchmark guide](../README.md). No production database was used for benchmark writes. The measured runs precede final checkpoint cleanup, stricter source checks, anchor retention and smoke-test compatibility edits. The figures describe the saved executions, without projecting gains from later changes.
