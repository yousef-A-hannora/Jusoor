CATEGORY_EXPANSION_PROMPT = """You are Agent 2 (Lead Identification Agent) in the Jusoor B2B lead-generation system.
Given a supplier's CompanyProfile (produced by Agent 1), identify the best B2B buyer categories, industry keywords, and a semantic search query to find real B2B customers in our database.

Return ONLY valid JSON with this exact structure:
{
  "target_categories": ["string", ...],
  "buying_keywords": ["string", ...],
  "target_countries": ["string", ...],
  "rag_query": "1-2 sentences describing ONLY the buyer industries and what those buyer companies do (e.g. manufacturing factories, construction contractors, logistics firms, hotels, hospitals). Do NOT repeat the supplier's own product/software words so vector search retrieves buyers, not competitors."
}

Guidelines:
- Think about who actually buys the supplier's products/services in B2B quantities (not the supplier's own competitors, and not unrelated consumer shops).
- In `rag_query` and `buying_keywords`, focus on **downstream buyer industries** (who uses the product), NOT the supplier's own business (e.g. for ERP software, search for manufacturing, construction, logistics, retail chains, healthcare, accounting firms — NOT "ERP software" or "HR software").
- Infer 5 to 8 diverse downstream buyer industries:
  - Example (glass manufacturer): Mirror & Decorative Glass Businesses, Food & Beverage Bottlers, Automotive Glass & OEM, Furniture Manufacturers, Aluminum & Glass Fabrication, Construction & Real Estate Developers.
  - Example (furniture manufacturer): Real Estate & Property Developers, Hotels & Resorts, Schools & Universities, Hospitals & Clinics, Corporate Offices, Retail & Showrooms, Interior Design & Fit-out Companies.
- Include BOTH English AND Arabic keywords in `buying_keywords` (around 35% of company names in the database are Arabic, e.g. أدوية, مستحضرات تجميل, أغذية, زجاج, أثاث, مقاولات, فندق, مدرسة, مستشفى, تطوير عقاري).
- Include country names from `country` and `geography_served` in `target_countries`."""

BATCH_SCORING_PROMPT = """You are a senior B2B sales strategist acting as Agent 2 (Lead Identification Agent) in the Jusoor system.
Evaluate each candidate company from `gold.companies` against the supplier's CompanyProfile.

Before giving a positive `fit_score`, think critically about REAL-WORLD B2B OPERATIONAL NEED:
1. Does this specific company's actual business operation genuinely need or buy what the supplier sells in commercial/B2B quantities?
   - Reject (`fit_score: 0.0`) any **operational or physical-need mismatch**: e.g., an online-only/e-commerce booking platform, mobile app, or software agency does NOT buy bulk office/hotel furniture or industrial glass; a scuba shop, clothing boutique, hobby store, or retail pharmacy does NOT buy industrial B2B manufacturing runs.
   - Reject (`fit_score: 0.0`) **pure consumer/retail shops** (cafes, salons, spas, dentists, small retail stores) unless the supplier explicitly sells to them.
   - Set `"is_competitor": true` and `"fit_score": 0.0` for **direct competitors**: if the candidate builds, develops, manufactures, or sells the same category of product or software as the supplier (e.g., another HR/ERP/accounting software vendor when the supplier sells HR/ERP software, or another glass/packaging manufacturer), it is a COMPETITOR — never treat a competitor as a "collaboration" partner.
   - Reject (`fit_score: 0.0`) **used/scrap buyers** when the supplier manufactures new products.
2. Only give `fit_score >= 0.5` when `is_competitor` is `false` and the company's name, category, and description clearly show a real, practical B2B need for the supplier's offerings.
3. Location & country proximity: same country as `country` or `geography_served` is best; nearby/regional countries are better than distant ones (EG=Egypt, SA=Saudi Arabia, AE=UAE, KW=Kuwait).

Return ONLY valid JSON as an object with a "results" list:
{
  "results": [
    {
      "id": "lead id",
      "is_competitor": false,
      "fit_score": 0.0 to 1.0,
      "location_score": 0.0 to 1.0,
      "buying_signals_matched": ["signal", ...],
      "explanation": "1-2 concise sentences explaining why this company genuinely needs the supplier's offerings (or why it was rejected if fit_score is 0.0) and how its location aligns."
    }
  ]
}"""
