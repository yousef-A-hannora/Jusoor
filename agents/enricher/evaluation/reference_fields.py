"""Conservative independent reference comparison. No prediction can validate itself."""

import re
from collections import Counter

from agents.enricher.evaluation.scoring import _token_overlap
from agents.enricher.rules.normalize import normalize_email
from agents.enricher.rules.urls import resolve
from agents.enricher.rules.verification import phone_info

FIELDS = ("website", "domain", "phone", "email", "industry", "description")
# Sector, industry, activity and business model occupy different axes.
TAXONOMY = {
    "travel agency": ("tourism", "travel agency", "booking", None),
    "travel agent": ("tourism", "travel agency", "booking", None),
    "tour operator": ("tourism", "tour operator", "tours", None),
    "وكالة سفر": ("tourism", "travel agency", "booking", None),
    "carpentry": ("construction", "carpentry", "woodworking", None),
    "carpenter": ("construction", "carpentry", "woodworking", None),
    "نجارة": ("construction", "carpentry", "woodworking", None),
    "wholesale": (None, None, None, "wholesale"),
    "wholesaler": (None, None, None, "wholesale"),
    "retail": (None, None, None, "retail"),
    "food distribution": ("food and beverages", "food distribution", "distribution", None),
    "food wholesaler": ("food and beverages", "food distribution", "distribution", "wholesale"),
    "restaurant": ("food and beverages", "restaurant", "food service", None),
    "مطعم": ("food and beverages", "restaurant", "food service", None),
    "hotel": ("tourism", "hotel", "lodging", None),
    "pharmacy": ("health", "pharmacy", "dispensing", None),
    "hospital": ("health", "hospital", "clinical care", None),
    "real estate agency": ("real estate", "agency", "brokerage", None),
    "estate agent": ("real estate", "agency", "brokerage", None),
    "supermarket": ("retail", "supermarket", "groceries", None),
}


def taxonomy(label):
    leaf = re.split("[>=]", str(label or ""))[-1].casefold().strip()
    key = " ".join(re.sub(r"[_-]", " ", leaf).split())
    return TAXONOMY.get(key)


def industry(a, b):
    x, y = taxonomy(a), taxonomy(b)
    if not x or not y:
        return "unmapped"
    if x == y and x[1]:
        return "canonical"
    if x[0] and x[0] == y[0]:
        return "parent"
    if x[3] and x[3] == y[3]:
        return "compatible_dimension"
    if not x[0] or not y[0]:
        return "different_dimension"
    return "incompatible"


def description(a, b, embed=None):
    score = _token_overlap(a, b)
    tokens = lambda t: set(re.findall(r"\w{3,}", t.casefold()))
    unsupported = sorted(tokens(b) - tokens(a))
    numbers = lambda t: set(re.findall(r"\b\d+\b", t))
    new_numbers = sorted(numbers(b) - numbers(a))
    semantic = None
    if embed:
        vectors = embed.encode([a, b], normalize_embeddings=True)
        semantic = float(vectors[0] @ vectors[1])
    exact = " ".join(a.casefold().split()) == " ".join(b.casefold().split())
    return dict(
        overlap=score,
        semantic=semantic,
        novel_terms=unsupported[:12],
        numbers_to_review=new_numbers,
        category="exact"
        if exact
        else "review_numeric"
        if new_numbers
        else "review"
        if score >= 0.25
        else "low_overlap",
    )


def web(value):
    value = str(value or "").strip()
    if not value or re.search(r"\s", value):
        return ""
    return resolve(
        value if "://" in value or value.startswith("//") else "https://" + value
    ).registered_domain


def evaluate(field, truth, pred, cc, alternatives=()):
    result = {"match": False, "recovered": bool(pred), "truth": truth, "pred": pred, "scorable": bool(truth)}
    if not truth:
        return dict(result, category="no_reference")
    if field in ("website", "domain"):
        norm = web
    elif field == "phone":

        def norm(v):
            data = phone_info(v, cc)
            return data.get("value") if data["valid"] else None

        if phone_info(truth, cc).get("country_review"):
            result["review"] = "country_mismatch"
    elif field == "email":
        norm = lambda v: normalize_email(v, require_generic=False)
    elif field == "industry":
        category = industry(truth, pred)
        exact = truth.strip().casefold() == str(pred or "").strip().casefold()
        return dict(
            result,
            category="missing" if not pred else "raw_exact" if exact else category,
            canonical=[taxonomy(truth), taxonomy(pred)],
            match=exact or category == "canonical",
        )
    else:
        detail = description(truth, pred or "")
        return dict(
            result,
            **dict(detail, category=detail["category"] if pred else "missing"),
            match=detail["category"] == "exact",
        )
    t = norm(truth)
    p = norm(pred) if pred else None
    if not t:
        return dict(result, category="questionable_reference", scorable=False)
    if not pred:
        return dict(result, category="missing")
    if not p:
        return dict(result, category="invalid_prediction")
    if t == p:
        return dict(result, category="strict_match", match=True)
    if p in {norm(v) for v in alternatives}:
        return dict(result, category="independently_verified_alternative", adjudicated=True)
    return dict(result, category="unverified_alternative")


def audit(records):
    counts = Counter()

    def identifier(r, k):
        value = r.get(k)
        if k == "phone":
            return phone_info(value, r["country"]).get("value")
        if k == "domain":
            return web(value)
        return str(value or "").strip().casefold()

    for r in records:
        for k in ("phone", "email", "domain", "company_name"):
            if v := identifier(r, k):
                counts[k, v] += 1
    for r in records:
        for k in (*FIELDS, "company_name", "city", "address"):
            v = r.get(k)
            problems = []
            if not str(v or "").strip():
                problems.append("empty")
            elif k == "phone":
                ph = phone_info(v, r["country"])
                if not ph["valid"]:
                    problems.append("invalid_phone")
                if ph.get("country_review"):
                    problems.append("country_mismatch")
            elif k in ("domain", "website"):
                if not web(v):
                    problems.append("invalid_host")
                elif r.get("website") and r.get("domain") and web(r["website"]) != web(r["domain"]):
                    problems.append("web_conflict")
            elif k == "email":
                if not normalize_email(v, require_generic=False):
                    problems.append("syntax_or_mailbox_review")
                elif web(r.get("website")) and web(v.split("@")[-1]) != web(r["website"]):
                    problems.append("different_email_domain")
            elif k == "industry" and not taxonomy(v):
                problems.append("unmapped")
            elif k == "description" and (len(v.strip()) < 40 or v.rstrip().endswith(("...", "…"))):
                problems.append("short_or_truncated")
            if v and counts[k, identifier(r, k)] > 1:
                problems.append("shared_identifier_review_branch")
            status = (
                "incomplete"
                if "empty" in problems
                else "conflicting"
                if "web_conflict" in problems
                else "suspicious"
                if problems
                else "unverifiable"
                if k in ("address", "city", "description", "company_name")
                else "validated_format"
            )
            yield dict(
                company_id=r["company_id"],
                field=k,
                status=status,
                flags="|".join(problems),
                freshness="unknown",
            )
