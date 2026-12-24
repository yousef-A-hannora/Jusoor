"""Per-job observations. A search hint can guide discovery without becoming a fact."""
from dataclasses import dataclass, field
import re
from urllib.parse import urlsplit

from agents.enricher.identity import clean_company_name
from agents.enricher.pipeline import _is_official_candidate, _merge_evidence, _phone_contradicts_country
from agents.enricher.tools.normalize import (
    FREE_EMAIL_DOMAINS, extract_contacts_from_text, normalize_domain, normalize_field, phone_candidates,
)
from agents.enricher.tools.social import SocialCandidate
from shared.schemas.enrichment_schemas import ENRICHABLE_FIELDS, EnrichmentJob, FieldConflict, FieldEvidence

# Additional listing hosts observed in the masked audit. Keep them as evidence.
LISTINGS = {"arablocal.com", "mapcarta.com", "findhealthclinics.org", "therapr.com",
            "citysearch.ae", "directmap.info", "wiktionary.org"}


def source_group(url: str) -> str:
    """Group subdomains conservatively, including common regional second-level suffixes."""
    host = normalize_domain(url)
    if not host:
        return ""
    parts = host.split(".")
    depth = 3 if len(parts[-1]) == 2 and parts[-2] in {"com", "org", "net", "co", "edu", "gov"} else 2
    return ".".join(parts[-depth:])


def candidate_site(url: str) -> bool:
    host = normalize_domain(url)
    return bool(host and _is_official_candidate(url) and not any(
        host == d or host.endswith("." + d) for d in LISTINGS
    ))


@dataclass
class CompanyContext:
    job: EnrichmentJob
    original: dict = field(init=False)
    wanted: list[str] = field(init=False)
    filled: dict[str, FieldEvidence] = field(default_factory=dict)
    observations: dict[str, list[FieldEvidence]] = field(default_factory=dict)
    conflicts: list[FieldConflict] = field(default_factory=list)
    sources: list[tuple[str, str, str]] = field(default_factory=list)
    sites: list[str] = field(default_factory=list)
    links: list[str] = field(default_factory=list)
    facebook: dict[str, SocialCandidate] = field(default_factory=dict)
    queries: list[str] = field(default_factory=list)
    visited: set[str] = field(default_factory=set)
    pages: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    trace: list[dict] = field(default_factory=list)
    signals: list[str] = field(default_factory=list)
    confidence: float = 0.0
    alias: str | None = None
    accepted_site: str | None = None
    site_attempts: int = 0
    social_done: bool = False
    extraction_count: int = 0
    extracted_through: int = 0
    social_site: str | None = None
    search_down: bool = False

    def __post_init__(self):
        self.original = dict(self.job.known, company_name=self.job.company_name, country=self.job.country)
        if self.job.city:
            self.original["city"] = self.job.city
        self.wanted = [k for k in self.job.missing_fields or ENRICHABLE_FIELDS if not self.original.get(k)]
        site = self.original.get("website") or self.original.get("domain")
        if site:
            self.offer_site(str(site))

    def offer_site(self, url):
        if not candidate_site(url):
            return
        if "://" not in url:
            url = "https://" + url
        if urlsplit(url).scheme in {"http", "https"} and url not in self.sites:
            self.sites.append(url)

    def remaining(self):
        return [k for k in self.wanted if k not in self.filled]

    def facts(self):
        return {**self.original, **{k: v.value for k, v in self.filled.items()}}

    def hint(self, field):
        value = self.facts().get(field)
        if value:
            return value
        candidates = {ev.value for ev in self.observations.get(field, [])}
        return next(iter(candidates)) if len(candidates) == 1 else None

    def mail_domain(self):
        email = self.hint("email")
        domain = normalize_domain(email.split("@")[-1]) if email and "@" in email else None
        if domain and domain not in FREE_EMAIL_DOMAINS and candidate_site(domain):
            return domain
        return None

    def ownership_hint(self, url: str) -> str | None:
        host = normalize_domain(url)
        if not host:
            return None
        if host == normalize_domain(self.original.get("domain") or self.original.get("website")):
            return "known domain"
        if host == self.social_site:
            return "social link"
        if host == self.mail_domain() and (
            self.original.get("email") or any(
                e.value == self.hint("email") and source_group(e.source_url) != source_group(url)
                for e in self.observations.get("email", [])
            )
        ):
            return "email domain"
        brand = source_group(host).split(".")[0].replace("-", "")
        for name in (self.job.company_name, self.alias):
            if name:
                compact = re.sub(r"[^a-z0-9]", "", clean_company_name(name))
                if len(brand) >= 4 and len(compact) >= 4 and (
                    compact == brand or compact.startswith(brand) and len(brand) >= 0.6 * len(compact)
                    or brand.startswith(compact) and brand[len(compact):] in {"eg", "ae", "kw", "sa", "uae", "ksa"}
                ):
                    return "brand domain"
        return None

    def resolve_contact(self, key: str):
        """Prefer a verified site, then a social page, then corroborated snippets. Abstain on ties."""
        rank = {"structured": 3, "social": 2, "search_snippets": 1}
        votes = {}
        for ev in self.observations[key]:
            group = source_group(ev.source_url)
            if group:
                hosts = votes.setdefault(ev.value, {})
                if group not in hosts or (rank[ev.method], ev.confidence) > (
                    rank[hosts[group].method], hosts[group].confidence
                ):
                    hosts[group] = ev
        choices = []
        for hosts in votes.values():
            best = max(hosts.values(), key=lambda e: rank[e.method])
            if len(hosts) >= 2 or (best.method != "search_snippets" and best.confidence > 0.72):
                # A corroborated official/social number beats a lone line on a page.
                supported = key == "phone" and len(hosts) >= 2 and best.method != "search_snippets"
                choices.append(((supported, rank[best.method], len(hosts)), best))
        choices.sort(key=lambda pair: pair[0], reverse=True)
        if not choices:
            return
        winner = choices[0][1]
        for _, other in choices[1:]:
            conflict = FieldConflict(field=key, existing_value=winner.value, candidate_value=other.value,
                                     source_url=other.source_url, snippet=other.snippet)
            if conflict not in self.conflicts:
                self.conflicts.append(conflict)
        if len(choices) > 1 and choices[0][0] == choices[1][0]:
            self.filled.pop(key, None)
        else:
            self.filled[key] = winner

    def observe(self, url, text, method, structured=None):
        """Extract immediately. A repeated URL or another page on the same host adds no vote."""
        if text and (method != "search_snippets" or sum(s[2] == method for s in self.sources) < 5):
            self.sources.append((url, text, method))
        raw = extract_contacts_from_text(text, country=self.job.country)
        raw.update({k: v for k, v in (structured or {}).items() if v})
        items = list(raw.items())
        primary = None
        if "phone" in self.wanted:
            # Secondary numbers need an independent source before they can win.
            primary = normalize_field("phone", raw.get("phone"), country=self.job.country)
            numbers = dict.fromkeys(phone_candidates(text, self.job.country))
            items.extend(("phone", n) for n in list(numbers)[:5] if n != primary)
        for k, value in items:
            if k not in ENRICHABLE_FIELDS or k in ("website", "domain"):
                continue
            val = normalize_field(k, value, country=self.job.country, company_name=self.job.company_name)
            if not val or (k == "phone" and _phone_contradicts_country(val, self.job.country)):
                continue
            secondary = k == "phone" and k in self.wanted and val != primary
            trusted = method != "search_snippets"
            evidence = FieldEvidence(value=val, source_url=url, snippet=str(value)[:180],
                                     method=method, confidence=0.72 if secondary or not trusted else 0.88)
            observations = self.observations.setdefault(k, [])
            if evidence not in observations:
                observations.append(evidence)
            if k in self.wanted and k in ("phone", "email"):
                self.resolve_contact(k)
            elif k in self.wanted and trusted:
                self.accept({k: evidence})
        if method == "search_snippets" and raw.get("website"):
            self.offer_site(raw["website"])
        if method == "social" and raw.get("website"):
            self.social_site = normalize_domain(raw["website"])
            self.offer_site(raw["website"])

    def accept(self, items):
        for k, ev in items.items():
            if k not in self.wanted:
                continue
            existing = self.filled.get(k)
            if existing and existing.value != ev.value:
                self.conflicts.append(FieldConflict(field=k, existing_value=existing.value,
                    candidate_value=ev.value, source_url=ev.source_url, snippet=ev.snippet))
                if existing.method == "search_snippets" and ev.method == "structured":
                    self.filled.pop(k)
            _merge_evidence(self.filled, self.conflicts, self.original, {k: ev}, self.notes)
