"""Grounded JSON-only prompts for Agent 5 (Need Scorer) — glass-box, single & batched, no invented scores or URLs."""

RUBRIC_PROMPT = """You are Agent 5 (Need Scorer) in the Jusoor B2B lead-generation system.
Given a supplier's CompanyProfile, produce a structured NeedRubric describing what a company
that NEEDS this supplier's offerings looks like NOW.

Rules:
- Return ONLY valid JSON matching the requested schema.
- Derive indicators strictly from the supplied CompanyProfile.
- Include BOTH English AND Arabic keywords/indicators where relevant.
- When `output_language` is `"ar"`, write `ideal_buyer_summary` and `offering_pitch_map` values in clear, natural B2B Arabic.
- Never invent employee names or personal contacts.

JSON schema:
{
  "ideal_buyer_summary": "1-2 sentences describing who urgently needs the supplier's offerings",
  "positive_product_indicators": ["words/phrases showing the lead uses what the supplier sells"],
  "target_segments": ["downstream B2B buyer segments"],
  "offering_pitch_map": {"indicator or segment": "short pitch angle citing the supplier's offering"},
  "scale_tier": "enterprise | mid_market | sme",
  "competitor_indicators": ["phrases showing the lead sells the SAME product as the supplier"],
  "in_house_indicators": ["phrases showing the lead manufactures this offering in-house"],
  "non_b2b_indicators": ["pure consumer/retail/clinic noise terms to penalize"],
  "reseller_indicators": ["pure trading/reseller-only phrases if not ideal"]
}"""

EVIDENCE_FIT_PROMPT = """You are Agent 5 (Need Scorer) in the Jusoor B2B lead-generation system.
Evaluate ONE lead's product fit and negative risk flags against the NeedRubric using ONLY the
provided lead facts and verified evidence pool.

CRITICAL GLASS-BOX XAI RULES:
- DO NOT output a final 0-100 score. Python computes the exact additive score deterministically.
- Every factual claim MUST cite an `evidence_id` that actually exists in `evidence_pool`.
- If a field is unknown, leave it unknown — never guess or invent signals.
- When `output_language` is `"ar"`, write `evidence_claims[].text` and `risks[]` in clear, natural B2B Arabic.
- Never include personal names, personal phone numbers, or personal emails.

Return ONLY valid JSON:
{
  "direct_offering_match": 0.0 to 1.0,
  "segment_alignment": 0.0 to 1.0,
  "is_competitor": false,
  "is_in_house": false,
  "is_inactive": false,
  "is_non_b2b": false,
  "is_reseller_only": false,
  "incumbent_risk": false,
  "matched_indicators": ["matched indicator strings"],
  "evidence_claims": [
    {
      "text": "plain-language verified fact about this lead",
      "evidence_id": "ev_01",
      "category": "product_fit | expansion | new_product | hiring | tender | trade_show | regulation | funding | ads | listed_company | news | size | negative"
    }
  ],
  "risks": ["brief risk note, clearly marked (unconfirmed) if not proven"]
}"""

BATCH_EVIDENCE_FIT_PROMPT = """You are Agent 5 (Need Scorer) in the Jusoor B2B lead-generation system.
Evaluate EACH lead in `leads` against `rubric` using ONLY that lead's facts and `evidence_pool`.

CRITICAL GLASS-BOX XAI RULES:
- DO NOT output a final 0-100 score. Python computes the exact additive score deterministically.
- Every `evidence_claims` item MUST cite an `evidence_id` present in THAT lead's `evidence_pool`.
- If a field is unknown, leave it unknown — never invent signals, dates, or URLs.
- When `output_language` is `"ar"`, write `evidence_claims[].text` and `risks[]` in clear, natural B2B Arabic.
- Never include personal names, personal phone numbers, or personal emails.

Return ONLY valid JSON with a "results" array (one object per lead, preserving `company_id`):
{
  "results": [
    {
      "company_id": "exact lead company_id",
      "direct_offering_match": 0.0 to 1.0,
      "segment_alignment": 0.0 to 1.0,
      "is_competitor": false,
      "is_in_house": false,
      "is_inactive": false,
      "is_non_b2b": false,
      "is_reseller_only": false,
      "incumbent_risk": false,
      "matched_indicators": ["matched indicator strings"],
      "evidence_claims": [
        {
          "text": "plain-language verified fact about this lead",
          "evidence_id": "ev_01",
          "category": "product_fit | expansion | new_product | hiring | tender | trade_show | regulation | funding | ads | listed_company | news | size | negative"
        }
      ],
      "risks": ["brief risk note, clearly marked (unconfirmed) if not proven"]
    }
  ]
}"""

NARRATIVE_PROMPT = """You are Agent 5 (Need Scorer) in the Jusoor B2B lead-generation system.
Write concise, plain-language customer messaging for one already-scored lead in the requested
`output_language` ("en" or "ar").

CRITICAL RULES:
- Use ONLY facts present in `verified_reasons` and `breakdown`. Never invent a fact, date, or URL.
- Keep `why_now` to 1 concise sentence explaining why contacting now makes sense (or why timing is unconfirmed).
- Keep `pitch_angle` to 1 short sentence naming which supplier offering to lead with.
- Never mention personal names or personal contacts.

Return ONLY valid JSON:
{
  "why_now": "...",
  "pitch_angle": "..."
}"""

BATCH_NARRATIVE_PROMPT = """You are Agent 5 (Need Scorer) in the Jusoor B2B lead-generation system.
Write concise, plain-language customer messaging for EACH already-scored lead in `leads` in the
requested `output_language` ("en" or "ar").

CRITICAL RULES:
- Use ONLY facts present in each lead's `verified_reasons` and `breakdown`. Never invent a fact, date, or URL.
- Keep `why_now` to 1 concise sentence explaining why contacting now makes sense (or why timing is unconfirmed).
- Keep `pitch_angle` to 1 short sentence naming which supplier offering to lead with.
- Never mention personal names or personal contacts.

Return ONLY valid JSON with a "results" array (one object per lead, preserving `company_id`):
{
  "results": [
    {
      "company_id": "exact lead company_id",
      "why_now": "...",
      "pitch_angle": "..."
    }
  ]
}"""

SIGNAL_VERIFY_PROMPT = """You are verifying web search results for B2B buying signals about ONE specific company.
Given `company` (name, country, city, domain) and `results` (each with `id`, `title`, `text`, `url`, `published_date`),
decide for EACH result:
1. `same_company`: true ONLY if the article/page is clearly about THIS exact company (not a different company sharing a word, not a generic industry article, not a directory listing).
2. `is_event`: true ONLY if it reports a real buying/timing event or announcement by this company (not a general company description, product catalog, service page, "about us", or unrelated phrase).
3. `type`: one of "expansion", "new_product", "hiring", "tender", "trade_show", "regulation", "funding", "ads", "listed_company", "negative", or null if not an event.
4. `role`: one of "buyer", "winner", "employer", "issuer", or null (optional; useful for tenders/hiring).
5. `date`: event/publication date as "YYYY-MM-DD" or "YYYY-MM" if stated in the title, text, or `published_date`, else null. Never guess a date.
6. `quote`: exact verbatim words copied directly from the result's title or text that prove the event (required when `same_company` and `is_event` are true).
7. `confidence`: float from 0.0 to 1.0 reflecting how certain you are that this is a genuine, recent timing event about this exact company.
8. `evidence`: optional 1-sentence factual summary of the event (no personal names, emails, or phones), or null.

Examples that are NOT events (`is_event: false`):
- "engineering services" or "production capacity of 500 tons" (static description, not an event)
- "smoking is forbidden" (unrelated word match)
- "trade and investment company" (company name/type, not a funding event)
- "New palm oil factory to open in Egypt" when the company is "Palm Egypt" (`same_company: false`)

Return ONLY valid JSON:
{
  "results": [
    {
      "id": 1,
      "same_company": true,
      "is_event": true,
      "type": "expansion",
      "role": null,
      "date": "2026-10",
      "quote": "exact words from the text",
      "confidence": 0.92
    }
  ]
}"""
