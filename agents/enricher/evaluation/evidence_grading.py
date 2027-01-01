"""Stage-aware grading of immutable records. Nothing here is imported by the workflow."""

import re
from collections import Counter
from math import ceil

from agents.enricher.evaluation.reference_fields import FIELDS, description
from agents.enricher.rules.normalize import normalize_domain, normalize_phone
from agents.enricher.rules.quality import page_kind, supported_claims
from agents.enricher.rules.taxonomy import agreement, classify, normalize
from agents.enricher.workflow.lifecycle import lifecycle

CONTACT = {"phone", "email"}
WEB = {"website", "domain"}
ACTIVITIES = {
    "design_jewelry": r"jewelry design\w*|design\w* jewelry|تصميم (?:ال)?مجوهرات",
    "sell_jewelry": r"jewelry (?:store|retail|shop)|بيع المجوهرات",
    "swimming_pools": r"(?:build\w*|construct\w*|renovat\w*)\b.{0,28}swimming pools?|swimming pool construction|انشاء حمامات السباحة",
    "carpentry": r"carpentry|woodwork\w*|joinery|النجارة|نجارة",
    "dentistry": r"dentist\w*|dental|طب الاسنان",
    "travel_agency": r"travel agenc\w*|وكالة سفر",
    "tour_operator": r"tour operator|tour packages|تنظيم الرحلات",
    "transport": r"limousine|chauffeur\w*|passenger transport\w*|luxury transportation|نقل الركاب",
    "preschool": r"early (?:years|childhood) education|nurser(?:y|ies)|preschool|حضانة اطفال",
    "wholesale": r"wholesale\w*|بالجملة",
    "maps": r"mapping|digital maps|geospatial|خرائط",
    "bookstore": r"bookstore|book shop|بيع الكتب",
}


def ratio(a, b):
    return round(a / b, 5) if b else None


def activity(text):
    text = normalize(text)
    return {k for k, v in ACTIVITIES.items() if re.search(rf"\b(?:{v})\b", text)} or (
        {classify(text)} if classify(text) else set()
    )


def grade_description(ref, pred, evidence, entity=None, branch=None, embed=None):
    legacy = description(ref, pred, embed)
    a, b = activity(ref), activity(pred)
    equal = normalize(ref) == normalize(pred) and bool(normalize(pred))
    consistent = True if equal else a == b if a and b else None
    semantic = (
        legacy["semantic"]
        if embed
        else ratio(len(a & b), len(a | b))
        if a and b
        else None
    )
    claims = supported_claims(pred, evidence)
    unsupported = [x["claim"] for x in claims if not x["supported"]]
    neg = lambda s: bool(
        re.search(r"\b(?:not|never|without|no|لا|لم|ليس|غير)\b", normalize(s))
    )
    years = lambda s: set(
        re.findall(
            r"(?:founded|established|تاسست)\s*(?:in |عام )?(\d{4})", normalize(s)
        )
    )
    contradictions = []
    if neg(ref) != neg(pred):
        contradictions.append("polarity_review")
    if years(ref) and years(pred) and years(ref).isdisjoint(years(pred)):
        contradictions.append("founding_year")
    if consistent is False and not a & b:
        contradictions.append("different_activity")
    if entity is False or branch is False:
        contradictions.append("entity_or_branch")
    grounded = bool(claims and not unsupported)
    decision = (
        "contradiction"
        if contradictions
        else "needs_review"
        if not (consistent and grounded and entity and branch)
        else "exact"
        if equal
        else "semantic_match"
    )
    return dict(
        lexical_score=legacy["overlap"],
        semantic_score=semantic,
        activity_consistent=consistent,
        entity_consistent=entity,
        branch_consistent=branch,
        unsupported_claims=unsupported,
        contradictions=contradictions,
        grounded=grounded,
        claims=claims,
        decision=decision,
    )


def domain_decision(ref, pred, review):
    host = normalize_domain(pred)
    if not host or not ref:
        return "INSUFFICIENT_EVIDENCE"
    reviewed = all(
        review.get(k)
        for k in (
            "review_date",
            "reviewer",
            "independent_source",
            "scope",
            "reviewer_decision",
        )
    )
    if reviewed and host in review.get("rejected_domains", []):
        return (
            "WRONG_BRANCH"
            if review["reviewer_decision"] == "WRONG_BRANCH"
            else "WRONG_COMPANY"
        )
    if reviewed and host in review.get("historical_domains", []):
        return "HISTORICAL_REFERENCE"
    if normalize_domain(ref) == host:
        return "EXACT_MATCH"
    if (
        reviewed
        and review["reviewer_decision"] == "VERIFIED_ALTERNATIVE"
        and host in review.get("accepted_domains", [])
    ):
        return "VERIFIED_ALTERNATIVE"
    return "NEEDS_REVIEW"


def failure(candidate, decision, complete):
    if decision == "EXACT_MATCH":
        return "RECOVERED"
    if not candidate or not candidate["discovered"]:
        return "NOT_DISCOVERED" if complete else "INSUFFICIENT_TRACE_DATA"
    stage = candidate["rejection_stage"]
    reasons = candidate["rejection_reasons"]
    if stage == "dns" or "dns_resolution_failure" in reasons:
        return "DNS_FAILURE"
    if "robots_disallowed" in reasons:
        return "ROBOTS_DISALLOWED"
    if "javascript_required" in reasons:
        return "JAVASCRIPT_REQUIRED"
    if candidate["fetch_success"] is False:
        return "HTTP_FAILURE" if any("http_" in e for e in reasons) else "FETCH_FAILURE"
    return {
        "branch": "BRANCH_CONFLICT",
        "identity": "FETCHED_IDENTITY_REJECTED",
        "ownership": "OWNERSHIP_NOT_VERIFIED",
        "filter": "FILTERED_BEFORE_VISIT",
        "source": "FIELD_REJECTED",
        "selection": "DISCOVERED_NOT_SELECTED",
    }.get(
        stage, "FIELD_REJECTED" if candidate["accepted"] else "INSUFFICIENT_TRACE_DATA"
    )


def contact_funnel(field, truth, r, match, verified, country):
    def same(value):
        if not value:
            return False
        if field == "phone":
            a = normalize_phone(truth, country)
            return bool(a and a == normalize_phone(value, country))
        return value.casefold() == truth.casefold()

    observations = [
        e
        for e in r["evidence_store"]
        if e["field"] == field and same(e["normalized_value"])
    ]
    pages = [
        e
        for t in r["action_trace"]
        for e in t.get("fetch_events", [])
        if not e.get("error_type")
    ]
    on_page = any(e["source_type"] == "structured" for e in observations) or any(
        any(
            same(x)
            for x in [
                p.get("structured", {}).get(field),
                p.get("detected", {}).get(field),
                *(p.get("phones", []) if field == "phone" else []),
            ]
        )
        for p in pages
    )
    detected = bool(observations or on_page)
    return dict(
        field=field,
        reference=truth,
        source_discovered=True if detected else None,
        observed_in=[e["source_url"] for e in observations],
        page_accessible=True if on_page else None,
        present_in_fetched_content=True if on_page else None,
        detected=True if detected else None,
        normalized=True if observations else None,
        proposed=bool(match),
        accepted=bool(match and verified),
        rejected=any(
            e["verification_status"] in {"invalid", "country_review"}
            for e in observations
        )
        or None,
        persisted=None,
        reason="VERIFIED"
        if match and verified
        else "PROPOSED_ONLY"
        if match
        else "FIELD_NOT_SELECTED"
        if observations
        else "DETECTED_WITHOUT_LEDGER"
        if detected
        else "INSUFFICIENT_TRACE_DATA",
    )


def item(row, ref, review, legacy=False, cache=None):
    r = row["result"]
    policy = r["verification"]
    trace = r["action_trace"]
    records = r["url_records"]
    # Rebuild query provenance for V1 by matching the ordered recorded hits.
    queries = r["queries_used"]
    hits = {}
    if cache is not None:
        for q in queries:
            for pos, h in enumerate(cache.get(q, []), 1):
                hits.setdefault(h["url"], []).append(dict(position=pos, query=q, **h))
        records = [dict(rec) for rec in records]
        for rec in records:
            url = rec.get("canonical_url")
            if "ranking" in rec and hits.get(url):
                hit = hits[url].pop(0)
                rec.update(
                    query=hit["query"], position=hit["position"], snippet=hit["snippet"]
                )
    evidence = r["evidence_store"]
    candidates = lifecycle(records, trace, evidence)
    host = normalize_domain(ref.get("domain") or ref.get("website"))
    candidate = next((d for d in candidates if d["domain"] == host), None)
    exhaustive = bool(
        queries
        and "search_unavailable" not in r["notes"]
        and (
            all(q in cache for q in queries)
            if cache is not None
            else "domain_lifecycle" in r
        )
    )
    fields = []
    contacts = []
    for key in FIELDS:
        ev = r["filled"].get(key, {})
        pred = ev.get("value")
        truth = ref.get(key)
        old = row["score"]["field_scores"].get(key, {})
        exact = bool(old.get("match"))
        proof = [
            dict(e)
            for e in evidence
            if e["field"] == key and e["normalized_value"] == pred
        ]
        verified = bool(
            pred
            and (
                policy["website_verified"]
                if key in WEB
                else any(
                    e["verification_status"] in ("verified", "site_supported")
                    and (key in CONTACT or e["source_type"] == "structured")
                    for e in proof
                )
            )
        )
        detail = {}
        decision = "EXACT_MATCH" if exact else "REFERENCE_MISMATCH"
        if key in WEB:
            decision = domain_decision(truth, pred, review)
        elif key == "industry":
            decision = agreement(truth, pred)
            detail = dict(
                canonical_reference=classify(truth), canonical_prediction=classify(pred)
            )
        elif key == "description" and pred and truth:
            for e in proof:
                if "supporting_text" not in e and e["source_type"] == "search_snippets":
                    e["supporting_text"] = next(
                        (
                            rec["snippet"]
                            for rec in records
                            if rec.get("canonical_url") == e["source_url"]
                            and rec.get("snippet")
                            and e["snippet"]
                            and e["snippet"] in rec["snippet"]
                        ),
                        "",
                    )
            scope = next((e.get("branch") for e in proof if e.get("branch")), None)
            site = policy["website_verified"] and normalize_domain(
                ev["source_url"]
            ) == normalize_domain(r["filled"].get("domain", {}).get("value"))
            entity = True if site or scope == "SAME_ENTITY" else None
            branch = (
                False if scope in ("DIFFERENT_BRANCH", "REGIONAL_BRANCH") else entity
            )
            detail = grade_description(truth, pred, proof, entity, branch)
            decision = detail["decision"]
        if not truth:
            decision = (
                "ADDITIONAL_VERIFIED"
                if verified
                else "ADDITIONAL_UNRESOLVED"
                if pred
                else "NO_REFERENCE"
            )
        elif not pred:
            decision = (
                "TECHNICAL_FAILURE"
                if r["execution_status"] in ("timeout", "provider_error")
                and key in {"description", "industry"}
                else "ABSTENTION"
                if any(e["field"] == key for e in evidence)
                else "MISSING"
            )
        credit = (
            exact
            if legacy
            else decision
            in {
                "EXACT_MATCH",
                "VERIFIED_ALTERNATIVE",
                "canonical",
                "exact",
                "semantic_match",
            }
        )
        fields.append(
            dict(
                field=key,
                reference=truth,
                prediction=pred,
                source=ev.get("source_url"),
                method=ev.get("method"),
                verified=verified,
                legacy_match=exact,
                decision=decision
                if not legacy
                else ("MATCH" if exact else "MISMATCH" if pred else "MISSING")
                if truth
                else decision,
                matched=credit,
                detail=detail,
            )
        )
        if key in CONTACT and truth:
            contacts.append(
                contact_funnel(key, truth, r, exact, verified, ref["country"])
            )
    website = next(
        (f for f in fields if f["field"] in WEB and f["reference"]), fields[0]
    )
    stage = (
        failure(
            candidate, domain_decision(host, website["prediction"], review), exhaustive
        )
        if host
        else None
    )
    selected = bool(candidate and (candidate["visit_attempted"] or candidate["dns"]))
    return dict(
        company_id=ref["company_id"],
        company=ref["company_name"],
        country=ref["country"],
        fields=fields,
        website=website,
        contacts=contacts,
        reference_domain=host,
        stage=stage,
        rank=candidate["rank"] if candidate else None,
        selected=selected,
        reference_candidate=candidate,
        discovered=bool(candidate and candidate["discovered"]),
        candidates=candidates,
        identity=policy["identity_status"],
        gold=policy["proposed_tier"] == "gold",
        stop=r["stop_reason"],
        status=r["execution_status"],
        complete=not r["still_missing"],
        queries=len(queries),
        attempts=sum(t["cost"]["page_attempts"] for t in trace),
        calls=r["provider_calls"],
        seconds=r["seconds"],
        cache_hits=sum(
            t.get("cache_hit", False) for t in trace if t["action"] == "search"
        ),
        searches=sum(t["action"] == "search" for t in trace),
        events=[e for t in trace for e in t.get("fetch_events", [])],
        evidence=evidence,
        model_success=any(
            c["purpose"] == "extract" and not c["error"] for c in r["provider_calls"]
        ),
    )


def percentile(values, p):
    return sorted(values)[ceil(len(values) * p) - 1] if values else None


def stats(rows):
    scored = [f for f in rows if f["reference"]]
    proposed = [f for f in scored if f["prediction"]]
    matched = sum(f["matched"] for f in proposed)
    wrong = sum(f["decision"] in ("WRONG_COMPANY", "WRONG_BRANCH") for f in proposed)
    return dict(
        references=len(scored),
        predicted=len(proposed),
        matched=matched,
        coverage=ratio(len(proposed), len(scored)),
        precision=ratio(matched, len(proposed)),
        recall=ratio(matched, len(scored)),
        unscored=sum(bool(f["prediction"]) and not f["reference"] for f in rows),
        unresolved_additional=sum(
            f["decision"] == "ADDITIONAL_UNRESOLVED" for f in rows
        ),
        pipeline_verified_additional=sum(
            f["decision"] == "ADDITIONAL_VERIFIED" for f in rows
        ),
        independently_verified_additional=None,
        confirmed_wrong=sum(
            f["decision"] in ("WRONG_COMPANY", "WRONG_BRANCH") for f in proposed
        ),
        reference_disagreement=ratio(len(proposed) - matched, len(proposed)),
        reference_false_discovery_rate=ratio(len(proposed) - matched, len(proposed)),
        adjudicated_fdr=ratio(wrong, wrong + matched)
        if wrong + matched == len(proposed)
        else None,
    )


def totals(items, elapsed=None):
    n = len(items)
    fields = [f for x in items for f in x["fields"]]
    contacts = [f for f in fields if f["field"] in CONTACT]
    vc = [f for f in contacts if f["verified"]]
    logical = [x["website"] for x in items]
    web = [x for x in items if x["reference_domain"]]
    events = [e for x in items for e in x["events"]]
    pages = [e for e in events if e["stage"] == "page"]
    dns = [d["dns"] for x in items for d in x["candidates"] if d["dns"]]
    contact_pages = [e for e in events if page_kind(e["url"]) == "contact"]
    calls = [c for x in items for c in x["calls"]]
    model = [x for x in items if x["model_success"]]
    providers = {}
    for provider in sorted({str(c.get("provider")) for c in calls}):
        subset = [c for c in calls if str(c.get("provider")) == provider]
        latencies = [c["latency_ms"] for c in subset if c.get("latency_ms") is not None]
        providers[provider] = dict(
            calls=len(subset),
            errors=Counter(c["error"] for c in subset if c["error"]),
            p50_ms=percentile(latencies, 0.5),
            p95_ms=percentile(latencies, 0.95),
        )
    by_field = {k: stats([f for f in fields if f["field"] == k]) for k in FIELDS}
    descriptions = [
        f["detail"] for f in fields if f["field"] == "description" and f["detail"]
    ]
    ind = [
        f
        for f in fields
        if f["field"] == "industry" and f["reference"] and f["prediction"]
    ]
    lat = [x["seconds"] for x in items]
    verified = [f for f in fields if f["verified"]]
    rejected = [d for x in items for d in x["candidates"] if d["rejection_stage"]]
    web_predictions = [
        dict(f, prediction=f["prediction"] if f["verified"] else None) for f in logical
    ]
    verified_only = [
        dict(f, prediction=f["prediction"] if f["verified"] else None) for f in fields
    ]
    extracted = sum(
        len({(e["field"], e["normalized_value"]) for e in x["evidence"]}) for x in items
    )
    return dict(
        companies=n,
        fields=stats(fields),
        by_field=by_field,
        contacts=stats(contacts),
        logical_website=stats(logical),
        logical_fields=stats([f for f in fields if f["field"] not in WEB] + logical),
        verification=dict(
            ownership=stats(web_predictions),
            identity_precision=None,
            identity_recall=None,
            false_rejection_rate=None,
            wrong_branch_acceptance_rate=None,
            verified_alternatives=sum(
                f["decision"] == "VERIFIED_ALTERNATIVE" for f in logical
            ),
            identity=Counter(x["identity"] for x in items),
        ),
        stages=dict(
            discovered_domains=sum(
                d["discovered"] for x in items for d in x["candidates"]
            ),
            extracted_unique_values=extracted,
            proposed=stats(fields),
            accepted_website=stats(web_predictions),
            accepted_nonwebsite=None,
            verified=stats(verified_only),
            persisted=None,
        ),
        extraction=dict(
            address_precision=None,
            address_recall=None,
            industry_decisions=Counter(f["decision"] for f in ind),
            industry_canonical_accuracy=ratio(
                sum(f["decision"] == "canonical" for f in ind), len(ind)
            ),
            industry_hierarchical_only=ratio(
                sum(f["decision"] in {"more_specific", "broader"} for f in ind),
                len(ind),
            ),
            industry_semantic_agreement=ratio(
                sum(
                    f["decision"] in {"canonical", "more_specific", "broader"}
                    for f in ind
                ),
                len(ind),
            ),
            description_semantic_agreement=ratio(
                sum(d["activity_consistent"] is True for d in descriptions),
                len(descriptions),
            ),
            description_grounding=ratio(
                sum(d["grounded"] for d in descriptions), len(descriptions)
            ),
        ),
        retrieval=dict(
            discovery_recall=ratio(sum(x["discovered"] for x in web), len(web)),
            selection_recall=ratio(sum(x["selected"] for x in web), len(web)),
            recall_at={
                k: ratio(sum(bool(x["rank"] and x["rank"] <= k) for x in web), len(web))
                for k in (1, 3, 5)
            },
            mrr=ratio(sum(1 / x["rank"] for x in web if x["rank"]), len(web)),
            rejection_distribution=Counter(d["rejection_stage"] for d in rejected),
            funnel=Counter(x["stage"] for x in web),
        ),
        accessibility=dict(
            dns_success_observed=ratio(dns.count("resolved"), len(dns)),
            http_success=ratio(sum(not e["error_type"] for e in pages), len(pages)),
            robots_denied=sum(e["error_type"] == "robots_disallowed" for e in events),
            page_accessibility=ratio(
                sum(not e["error_type"] for e in events), len(events)
            ),
            contact_page_discovery_recall=None,
            contact_page_attempts=len(contact_pages),
            contact_page_fetch_success=ratio(
                sum(not e["error_type"] for e in contact_pages), len(contact_pages)
            ),
        ),
        business=dict(
            verified_contacts=len(vc),
            verified_contact_precision=stats(vc)["precision"],
            verified_contact_recovery=ratio(
                stats(vc)["matched"], stats(contacts)["references"]
            ),
            new_verified_contacts_per_company=ratio(len(vc), n),
            verified_fields=len(verified),
            companies_with_verified_contact=sum(
                any(f["verified"] and f["field"] in CONTACT for f in x["fields"])
                for x in items
            ),
            gold_eligible=sum(x["gold"] for x in items),
            gold_precision=None,
            gold_recall=None,
            cost_per_verified_contact=None,
            cost_per_verified_field=None,
            complete=sum(x["complete"] for x in items),
        ),
        operational=dict(
            queries_per_company=ratio(sum(x["queries"] for x in items), n),
            attempts_per_company=ratio(sum(x["attempts"] for x in items), n),
            model_calls_per_company=ratio(len(calls), n),
            tokens_per_company=ratio(sum(c["tokens"] for c in calls), n)
            if all(c.get("tokens") is not None for c in calls)
            else None,
            reported_tokens=sum(c.get("tokens") or 0 for c in calls),
            provider_error_rate=ratio(sum(bool(c["error"]) for c in calls), len(calls)),
            providers=providers,
            search_cache_hit_rate=ratio(
                sum(x["cache_hits"] for x in items), sum(x["searches"] for x in items)
            ),
            p50_seconds=percentile(lat, 0.5),
            p95_seconds=percentile(lat, 0.95),
            wall_seconds=elapsed,
            retries=sum(bool(c.get("retry")) for c in calls),
            cost_per_company=None,
            stop=Counter(x["stop"] for x in items),
            execution=Counter(x["status"] for x in items),
        ),
        successful_model_extraction_cohort=dict(
            companies=len(model), fields=stats([f for x in model for f in x["fields"]])
        ),
    )
