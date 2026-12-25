# Agent 5: Need Scorer (vision)

> **Changed on 2026-12-21, first step built:** [`service.py`](service.py) scores one lead per job, with any number of
> instances, straight after the identifier; every lead is a gold company. [`scorer.py`](scorer.py) covers product fit, size,
> reachability, confidence and the negative signs. Timing evidence is not collected yet and is reported as unknown.

```
background:  1 Data collector + 4 Enricher  ->  database (gold)
client:      2 Business profiler -> 3 Identifier (gold only) -> [5 Need scorer] -> customer
```

## In one sentence

Agent 5 takes the complete (or nearly complete) leads from agent 4, looks for evidence that each company **needs what
the customer sells, now**, and gives every lead a **need score with its reasons**, so the customer receives a list
ordered by who to call first and what to say.

## The difference from agent 3

Agent 3 answers "**could** this company buy from the customer?" (fit, from the database). Agent 5 answers "**does** it
need it, and **is now** a good time?" (need and timing, from fresh evidence). A perfect-fit company that just signed a
3-year contract with a competitor ranks below a good-fit company that is opening a new factory next month.

## Input

- The customer profile from agent 2 (offerings, target segments, geography, size signals).
- Agent 4's output: leads with filled fields, descriptions, products and evidence.
- The warehouse: `analytics.fact_signal` (8,217 activity signals today: mobile apps, hiring, exhibitions, ads, tenders,
  news, funding, expansion...).

A lead goes to agent 5 when its identity is confirmed and it has at least a description or a product list. Leads that
stay "not found" or "ambiguous" go back to agent 3's pool, not to the customer.

## What it looks for (need evidence)

Agent 5 translates the customer's offerings into "what would a company that needs this look like?". For Natpack
(plastic bottles, tubes, sleeves): a company that fills liquids, creams or powders into containers.

| Evidence type | Example (for a packaging maker) | Where |
|---|---|---|
| **Product fit** | sells syrups, shampoos, sauces, detergents: products that go in bottles or tubes | company website, agent 4 products list |
| **Growth / new capacity** | new factory, new production line, expansion, new market | news, company site, `fact_signal` (expansion) |
| **New products** | launches a new range or new pack sizes | company site, social posts, ads |
| **Hiring** | hiring packaging engineers, procurement, production staff | job sites, `fact_signal` (hiring) |
| **Buying activity** | tenders or RFQs for packaging, supplier registration pages | tender portals, `fact_signal` (tenders) |
| **Market presence** | exhibits at food / pharma / beauty trade shows, runs paid ads | `fact_signal` (exhibitor, ads), event catalogues |
| **Regulation** | new labelling or packaging rules for its sector, new product registrations | regulator sites (e.g. SFDA, EDA) |
| **Size** | number of products, branches, export countries, staff range | company site, LinkedIn page |
| **Negative** | makes its own packaging, closed or inactive, is a competitor, only resells | any of the above |

Every signal is stored with its URL, the snippet and the date. Recent signals count more than old ones.

## The score

`need_score` from 0 to 100, built from parts the customer can read:

| Part | Weight (start) | Question |
|---|---|---|
| Product fit | 35 | Do its products use what the customer sells? |
| Timing signals | 30 | Is something happening now (growth, launch, hiring, tender)? Older than 12 months counts less. |
| Size / capacity | 15 | Can it buy at the customer's scale (Natpack makes 1B+ units a year)? |
| Reachability | 10 | Do we have a company phone, email or website to contact? |
| Confidence | 10 | How much evidence, how strong, how many independent sources? |
| Negative signals | minus up to 40 | In-house packaging, competitor, inactive |

The weights are a starting point. They are tuned from results (see "Learning").

Bands for the customer: **Hot** (75+), **Warm** (50 to 74), **Later** (below 50).

## Output (what the customer sees)

```jsonc
{
  "run": {"run_id": "...", "profile_company": "Natpack", "generated_at": "..."},
  "leads": [
    {
      "rank": 1,
      "company_id": 123,
      "company_name": "...",
      "need_score": 82, "band": "hot", "score_confidence": "high",
      "breakdown": {"product_fit": 31, "timing": 26, "size": 11, "reachability": 9, "confidence": 8, "negative": -3},
      "why_now": "Announced a second production line for liquid products in October 2026.",
      "reasons": [
        {"text": "Sells syrups and suspensions in 100 ml and 120 ml bottles", "source_url": "https://...", "date": "2026-11-02"},
        {"text": "Hiring a packaging development engineer", "source_url": "https://...", "date": "2026-12-01"}
      ],
      "pitch_angle": "Pharma bottles with ISO 7 clean-room production",   // which offering to lead with
      "contact": {"phone": "+20...", "email": "info@...", "website": "https://..."},   // company channels only
      "risks": ["May already work with a large local supplier (not confirmed)"]
    }
  ]
}
```

Written in plain language, in the customer's language (Arabic or English), and every reason has a link the customer can
open. A reason without evidence is not shown.

## Learning from results

The customer marks each lead: contacted, replied, meeting, quote, deal, or not interested (with a reason). These outcomes
are saved per lead and per evidence type, and the weights are re-fitted regularly. Over time Jusoor learns, per sector,
which signals really predict a deal (for example "exhibits at a food show" may matter more than "runs ads").

## Rules

- People: only the lead's `decision_makers`, to say who to contact. No names or contacts of other employees, even when a
  job post or a news article shows them. Never score a person.
- No invented signals: every reason cites a fetched page; unknown stays unknown.
- Same collection rules as agents 1 and 4: robots.txt, rate limits, no CAPTCHA or login bypass, official search APIs.
- The score is advice, not a fact: the list shows the confidence and the evidence, and the customer decides.

## How we measure it

- **Ranking quality:** share of meetings and deals that came from the top 10 of the list (should be much higher than
  random order).
- **Evidence precision:** a person checks a sample of reasons each week (is the fact true, is it about this company?).
- **Time per lead** and **cost per lead** (search calls, pages, LLM tokens).

## Building it in steps

1. Product fit only: score from agent 4's description and products against the customer's offerings.
2. Add the signals already in the warehouse (`fact_signal`) with recency.
3. Add live search for timing signals (news, hiring, tenders, exhibitions).
4. Add the customer feedback loop and re-fit the weights.
