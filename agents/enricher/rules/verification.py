"""Evidence ledger and promotion gates. Scores are ordinal rule weights, not probabilities."""

from datetime import datetime, timezone

import phonenumbers as pn

from agents.enricher.rules.normalize import (
    FREE_EMAIL_DOMAINS,
    compute_data_level,
    normalize_email,
    normalize_phone,
    squash_for_match,
)
from agents.enricher.rules.quality import supported_claims
from agents.enricher.rules.urls import registered, resolve


def phone_info(raw, country):
    try:
        n = pn.parse(normalize_phone(raw, country) or str(raw), country)
    except pn.NumberParseException:
        return dict(valid=False, possible=False)
    region = pn.region_code_for_number(n)
    return dict(
        value=pn.format_number(n, pn.PhoneNumberFormat.E164),
        national=pn.format_number(n, pn.PhoneNumberFormat.NATIONAL),
        possible=pn.is_possible_number(n),
        valid=pn.is_valid_number(n),
        region=region,
        region_valid=pn.is_valid_number_for_region(n, country) if country else None,
        country_review=bool(region and country and region != country),
        contact_type=pn.PhoneNumberType.to_string(pn.number_type(n)),
    )


def email_kind(value, site):
    host = value.lower().split("@")[-1]
    if host in FREE_EMAIL_DOMAINS:
        return "free"
    if not normalize_email(value, require_generic=False):
        return "invalid"
    if site and registered(host) != registered(site):
        return "third_party_review"
    return "corporate_candidate"


def claim(c, key, ev, raw=None):
    u = resolve(ev.source_url)
    if not u.canonical_url:
        return
    for item in c.claims:
        if (
            item["field"],
            item["normalized_value"],
            item["source_url"],
            item["extraction_method"],
        ) == (
            key,
            ev.value,
            u.canonical_url,
            ev.method,
        ):
            return
    item = dict(
        id=f"E{len(c.claims) + 1}",
        field=key,
        value=raw or ev.value,
        normalized_value=ev.value,
        source_url=u.canonical_url,
        source_type=ev.method,
        source_domain=u.registered_domain,
        snippet=ev.snippet if c.v2 else ev.snippet[:180],
        extraction_method=ev.method,
        retrieved_at=datetime.now(timezone.utc).isoformat(),
        identity_confidence=c.confidence or None,
        field_confidence=ev.confidence,
        verification_status="unverified",
        supporting_evidence_ids=[],
        conflicting_evidence_ids=[],
        branch=None,
    )
    if c.v2:
        source = next(
            (
                s
                for s in reversed(c.source_records)
                if s["url"] == u.canonical_url
                and s["method"] == ev.method
                and (
                    not ev.snippet
                    or ev.snippet in s["text"]
                    or ev.snippet in s["structured"].values()
                    or key in ("phone", "email")
                )
            ),
            None,
        )
        if source:
            text = source["text"]
            if key in source["structured"]:
                text += "\n" + str(source["structured"][key])
            item.update(
                channel=source["channel"],
                branch=source["scope"],
                origin=source["origin"],
                supporting_text=text,
            )
    if key == "phone":
        item["validation"] = phone_info(ev.value, c.job.country)
    for prev in c.claims:
        if prev["field"] != key:
            continue
        if prev["normalized_value"] == ev.value:
            if prev["source_domain"] == item["source_domain"] or (
                item.get("origin") and item.get("origin") == prev.get("origin")
            ):
                continue
            relation = "supporting_evidence_ids"
        elif key in ("phone", "email", "description"):
            continue
        else:
            relation = "conflicting_evidence_ids"
        item[relation].append(prev["id"])
        prev[relation].append(item["id"])
    c.claims.append(item)


def decide(c, minimum=0.82):
    accepted = bool(c.accepted_site and c.confidence >= minimum and c.signals)
    verified_contacts = []
    for item in c.claims:
        key = item["field"]
        if key not in ("phone", "email"):
            if (
                accepted
                and item["source_domain"] == registered(c.accepted_site)
                and (not c.v2 or item["source_type"] == "structured")
            ):
                item["verification_status"] = "site_supported"
            if c.v2 and key == "description":
                item["claims"] = supported_claims(item["normalized_value"], [item])
                if not item["claims"] or not all(
                    part["supported"] for part in item["claims"]
                ):
                    item["verification_status"] = "review"
            continue
        v = item["normalized_value"]
        if key == "phone":
            check = item["validation"]
            if not check["valid"] or check.get("country_review"):
                item["verification_status"] = (
                    "country_review" if check.get("country_review") else "invalid"
                )
                continue
        else:
            item["contact_type"] = email_kind(v, c.accepted_site)
            if item["contact_type"] != "corporate_candidate":
                item["verification_status"] = "review"
                continue
        on_site = (
            accepted
            and item["source_domain"] == registered(c.accepted_site)
            and item["source_type"] == "structured"
        )
        independent = bool(item["supporting_evidence_ids"])
        if c.v2 and item["source_type"] == "social":
            independent = any(
                other["id"] in item["supporting_evidence_ids"]
                and other.get("branch") == "SAME_ENTITY"
                and other.get("origin") != item.get("origin")
                for other in c.claims
            )
        if on_site or independent:
            item["verification_status"] = (
                "verified"
                if on_site or (item["source_type"] == "social" and c.strong_social)
                else "corroborated"
            )
            filled = c.filled.get(key)
            current = c.original.get(key)
            if key == "phone":
                current = normalize_phone(current, c.job.country)
            else:
                current = normalize_email(current, require_generic=False)
            matches_record = filled.value == v if filled else on_site and current == v
            if matches_record and item["verification_status"] == "verified":
                verified_contacts.append(item["id"])
    signals = list(c.signals)
    if not accepted and verified_contacts and not c.signals:
        c.confidence = 0.82
        c.signals.append("strong social name with independent contact agreement")
        signals.append("public social contact corroborated by independent domain")
    critical = any(
        x.field in {"website", "domain", "city", "address"} for x in c.conflicts
    )
    if critical:
        status = "conflicting_evidence"
    elif accepted or verified_contacts:
        status = "verified"
    elif any(i["verification_status"] == "corroborated" for i in c.claims):
        status = "probable"
    else:
        status = "insufficient_evidence"
    # Listing evidence is for reporting only. Keep it out of site ownership and promotion signals.
    known_phone = normalize_phone(c.original.get("phone"), c.job.country)
    listing_domains = sorted(
        {
            item["source_domain"]
            for item in c.claims
            if item["field"] == "phone"
            and item["source_type"] == "search_snippets"
            and item["normalized_value"] == known_phone
            and item["source_url"] in c.listing_matches
            and item["verification_status"] == "corroborated"
            and item["source_domain"]
        }
    )
    listing_evidence = [
        f"listing matches name, city and original phone ({domain})"
        for domain in listing_domains
    ]
    listing_confidence = (
        0.70 if status == "probable" and len(listing_domains) >= 2 else 0.0
    )
    blockers = []
    if status != "verified" or not signals:
        blockers.append("identity_not_verified")
    if critical:
        blockers.append("critical_conflict")
    if not verified_contacts:
        blockers.append("no_verified_contact")
    if (
        c.v2
        and "description" in c.filled
        and not any(
            e["field"] == "description"
            and e["normalized_value"] == c.filled["description"].value
            and e["verification_status"] == "site_supported"
            for e in c.claims
        )
    ):
        blockers.append("description_needs_review")
    completeness = compute_data_level(c.facts())
    if completeness != "gold":
        blockers.append("incomplete_gold")
    previous = c.job.tier
    proposed = previous
    if not blockers:
        proposed = "gold"
    elif (
        previous == "bronze"
        and status == "verified"
        and verified_contacts
        and completeness == "silver"
    ):
        proposed = "silver"
    description = c.filled.get("description")
    description_supported = bool(
        previous == "silver"
        and status in {"probable", "insufficient_evidence"}
        and "description_needs_review" not in blockers
        and description
        and (text := squash_for_match(description.value))
        and text in c.description_pages.get(resolve(description.source_url).canonical_url, "")
    )
    return dict(
        previous_tier=previous,
        proposed_tier=proposed,
        promotion_allowed=proposed != previous,
        identity_status=status,
        company_identity=status,
        social_identity="verified"
        if any(
            e["id"] in verified_contacts and e["source_type"] == "social"
            for e in c.claims
        )
        else "probable"
        if c.strong_social
        else "insufficient_evidence",
        listing_identity="probable" if listing_domains else "insufficient_evidence",
        listing_confidence=listing_confidence,
        listing_evidence=listing_evidence,
        verification_status=status,
        blocking_reasons=blockers,
        promotion_reasons=signals,
        verified_contact_ids=verified_contacts,
        description_supported_without_verified_identity=description_supported,
        completeness=completeness,
        website_verified=accepted,
        minimum_site_score=minimum,
    )
