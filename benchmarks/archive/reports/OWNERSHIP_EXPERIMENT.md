# Exploratory visits and website ownership

## Root cause and implementation

The 19 diagnostic misses passed site nomination in `workflow/context.py::offer_site`. They had no `ownership_hint`, so `workflow/planner.py::next_action` skipped them. The planner's ordered categories are known domain, social link, an email domain with independent provenance, and a brand-domain match. The old planner has no scalar ranking score. Within each category, insertion order decides which page is visited first. Its initial candidate budget is capped at two, and accepting a site ends alternative-site visits.

With `ENRICHER_EXPLORATORY_VISITS` set above zero, the strong-signal path still runs first. A candidate from a relevant search result can enter exploration after site nomination and URL checks. The score is the larger of company-name similarity to the result title and to the registered-domain label. This arm uses a visit-only cutoff of 45 and breaks ties by search order. The existing relevance filter already checks title and snippet text. Geography and industry are not separate scoring features in this experiment. The page limit, exploratory limit, visited URLs and rejected registered domains constrain traversal. Sites that appear only in snippets still need a score from a qualifying result URL. The default is zero exploratory visits.

The second stage is the existing `workflow/adaptive.py::_visit` path. It reads the fetched page and structured organization, city and contact signals. The existing checks include source eligibility, ownership hint, identity score of at least 0.82, name or trusted-domain evidence, and rejection checks for conflicting branch, name, parking or foreign-script evidence. `CompanyContext.observe` only receives website evidence after this gate. A page with a matching name and city can still fail because it has no ownership hint. This is a deliberate property of the controlled experiment. The visit score plays no role in acceptance.

The one-page arm recorded this exact behavior for companies 7143, 80105 and 64741. All three reference pages scored 0.82 on name and city and had no recorded name, parking or branch conflict. Each still lacked an ownership hint. Four other fetched reference pages scored 0.40, with branch review on two. These cases support a follow-up test of independent ownership evidence. They do not establish ownership on their own.

## Protocol

Arm A reuses the saved original-gate SovereignEG run with one page. B, C and D use the exploratory policy with one, three and five pages. All arms use the frozen 100 IDs and the same first-search panel. The runner reuses public HTTP recordings and identical SovereignEG completions, then records missing public pages and any new prompts under the same model settings. Social and browser discovery retain the benchmark settings. The report discloses replay and live fetches separately, and only scores labels after predictions are saved.

Hybrid wall times include cache effects and should not be used as a cold performance ranking. Page attempts include reused responses and differ from transport-level HTTP requests, which can include robots and redirects. A reference disagreement or absent reference remains unadjudicated unless independent confirmation is available.

```powershell
foreach ($budget in 1,3,5) {
    python -m benchmarks.archive.run improved live --ownership --pages $budget --model --out "artifacts/website_ownership/P$budget"
}
python -m benchmarks.archive.ownership_report
```

The report generator writes `experiments.csv`, `blocked_19.csv`, and `reference_review.csv` and adds the results to the local diagnostic dashboard. The individual records and HTTP recordings are private benchmark evidence. All runs are dry runs.
