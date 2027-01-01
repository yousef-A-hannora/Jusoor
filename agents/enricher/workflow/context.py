"""Per-job observations. A search hint can guide discovery without becoming a fact."""

from dataclasses import asdict, dataclass, field

from agents.enricher.integrations.social import SocialCandidate
from agents.enricher.rules.evidence import merge_evidence
from agents.enricher.rules.normalize import (
    FREE_EMAIL_DOMAINS,
    extract_contacts_from_text,
    normalize_domain,
    normalize_field,
    phone_candidates,
)
from agents.enricher.rules.sources import (
    brand_domain,
    is_official_candidate,
    phone_contradicts_country,
    source_group,
)
from agents.enricher.rules.urls import registered, resolve
from agents.enricher.rules.verification import claim
from shared.schemas.enrichment_schemas import (
    ENRICHABLE_FIELDS,
    EnrichmentJob,
    FieldConflict,
    FieldEvidence,
)


@dataclass
class CompanyContext:
    job: EnrichmentJob
    v2: bool = False
    qualification: dict = field(default_factory=dict)
    source_records: list[dict] = field(default_factory=list)
    dns_checks: dict = field(default_factory=dict)
    channel_queries: dict = field(default_factory=dict)
    suppressed_queries: set[str] = field(default_factory=set)
    original: dict = field(init=False)
    wanted: list[str] = field(init=False)
    filled: dict[str, FieldEvidence] = field(default_factory=dict)
    observations: dict[str, list[FieldEvidence]] = field(default_factory=dict)
    conflicts: list[FieldConflict] = field(default_factory=list)
    sources: list[tuple[str, str, str]] = field(default_factory=list)
    description_pages: dict[str, str] = field(default_factory=dict)
    sites: list[str] = field(default_factory=list)
    links: list[str] = field(default_factory=list)
    facebook: dict[str, SocialCandidate] = field(default_factory=dict)
    queries: list[str] = field(default_factory=list)
    visited: set[str] = field(default_factory=set)
    skipped_hosts: set[str] = field(default_factory=set)
    fetch_events: list[dict] = field(default_factory=list)
    retry_url: str | None = None
    recovery_host: str | None = None
    retry_used: bool = False
    max_unique_domains: int = 3
    max_pages_per_site: int = 3
    attempts_by_domain: dict[str, int] = field(default_factory=dict)
    pages: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    trace: list[dict] = field(default_factory=list)
    signals: list[str] = field(default_factory=list)
    listing_matches: set[str] = field(default_factory=set)
    confidence: float = 0.0
    alias: str | None = None
    accepted_site: str | None = None
    site_attempts: int = 0
    social_done: bool = False
    extraction_count: int = 0
    extracted_through: int = 0
    social_site: str | None = None
    search_down: bool = False
    claims: list[dict] = field(default_factory=list)
    urls: list[dict] = field(default_factory=list)
    rejected: set[str] = field(default_factory=set)
    max_domains: int = 0
    generated: int = 0
    cache_hit: bool = False
    last_timings: dict = field(default_factory=dict)
    strong_social: bool = False
    exploratory_limit: int = 0
    exploratory_attempts: int = 0
    candidates: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    selected_rank: dict | None = None

    def __post_init__(self):
        from agents.enricher.rules.quality import qualify

        self.qualification = qualify(self.job.company_name)
        self.original = dict(
            self.job.known, company_name=self.job.company_name, country=self.job.country
        )
        if self.job.city:
            self.original["city"] = self.job.city
        self.wanted = [
            k
            for k in self.job.missing_fields or ENRICHABLE_FIELDS
            if not self.original.get(k)
        ]
        site = self.original.get("website") or self.original.get("domain")
        if site:
            self.offer_site(str(site))

    @property
    def page_attempts(self):
        return max(len(self.visited), sum(self.attempts_by_domain.values()))

    def can_visit(self, url, page_limit, *, retry=False):
        if (not retry and url in self.visited) or self.page_attempts >= page_limit:
            return False
        if normalize_domain(url) in self.skipped_hosts:
            return False
        domain = source_group(url)
        if not domain or domain in self.rejected:
            return False
        attempts = self.attempts_by_domain.get(domain, 0)
        return attempts < self.max_pages_per_site and (
            attempts > 0 or len(self.attempts_by_domain) < self.max_unique_domains
        )

    def record_visit(self, url):
        domain = source_group(url)
        self.visited.add(url)
        self.attempts_by_domain[domain] = self.attempts_by_domain.get(domain, 0) + 1

    def offer_site(self, url):
        if not is_official_candidate(url):
            return
        if "://" not in url:
            url = "https://" + url
        url = resolve(url).canonical_url
        if url and url not in self.sites and source_group(url) not in self.rejected:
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
        domain = (
            normalize_domain(email.split("@")[-1]) if email and "@" in email else None
        )
        if (
            domain
            and domain not in FREE_EMAIL_DOMAINS
            and is_official_candidate(domain)
        ):
            return registered(domain)
        return None

    def ownership_hint(self, url: str) -> str | None:
        host = normalize_domain(url)
        if not host:
            return None
        if host == normalize_domain(
            self.original.get("domain") or self.original.get("website")
        ):
            return "known domain"
        if host == self.social_site:
            return "social link"
        if host == self.mail_domain() and (
            self.original.get("email")
            or any(
                e.value == self.hint("email")
                and source_group(e.source_url) != source_group(url)
                for e in self.observations.get("email", [])
            )
        ):
            return "email domain"
        if brand_domain(host, self.job.company_name, self.alias):
            return "brand domain"
        return None

    def resolve_contact(self, key: str):
        """Prefer a verified site, then a social page, then corroborated snippets. Abstain on ties."""
        rank = {"structured": 3, "social": 2, "search_snippets": 1}
        votes = {}
        origins = set()
        for ev in self.observations[key]:
            group = source_group(ev.source_url)
            if self.v2 and ev.method == "search_snippets":
                source = next(
                    (s for s in self.source_records if s["url"] == ev.source_url), None
                )
                if source:
                    fingerprint = (ev.value, source["origin"])
                    if fingerprint in origins:
                        continue
                    origins.add(fingerprint)
            if group:
                hosts = votes.setdefault(ev.value, {})
                if group not in hosts or (rank[ev.method], ev.confidence) > (
                    rank[hosts[group].method],
                    hosts[group].confidence,
                ):
                    hosts[group] = ev
        choices = []
        for hosts in votes.values():
            best = max(hosts.values(), key=lambda e: rank[e.method])
            if len(hosts) >= 2 or (
                best.method != "search_snippets" and best.confidence > 0.72
            ):
                # A corroborated official/social number beats a lone line on a page.
                supported = (
                    key == "phone"
                    and len(hosts) >= 2
                    and best.method != "search_snippets"
                )
                choices.append(((supported, rank[best.method], len(hosts)), best))
        choices.sort(key=lambda pair: pair[0], reverse=True)
        if not choices:
            return
        winner = choices[0][1]
        for _, other in choices[1:]:
            conflict = FieldConflict(
                field=key,
                existing_value=winner.value,
                candidate_value=other.value,
                source_url=other.source_url,
                snippet=other.snippet,
            )
            if conflict not in self.conflicts:
                self.conflicts.append(conflict)
        if len(choices) > 1 and choices[0][0] == choices[1][0]:
            self.filled.pop(key, None)
        else:
            self.filled[key] = winner

    def observe(
        self,
        url,
        text,
        method,
        structured=None,
        *,
        allow_text=True,
        title="",
        scope="UNKNOWN",
    ):
        """Extract immediately. A repeated URL or another page on the same host adds no vote."""
        record = resolve(url)
        if not record.canonical_url:
            self.urls.append(asdict(record))
            return
        url = record.canonical_url
        if self.v2:
            from agents.enricher.rules.identity import is_hit_relevant
            from agents.enricher.rules.quality import channel, origin_key

            if (
                method == "search_snippets"
                and title
                and not is_hit_relevant(self.job.company_name, title, text)
            ):
                scope = "UNRELATED"
            self.source_records.append(
                dict(
                    url=url,
                    title=title,
                    text=text,
                    method=method,
                    channel=channel(url),
                    scope=scope,
                    structured=structured or {},
                    origin=origin_key(url, text),
                )
            )
            if scope in {
                "DIFFERENT_BRANCH",
                "REGIONAL_BRANCH",
                "PARENT_COMPANY",
                "SUBSIDIARY",
                "FRANCHISE",
                "UNRELATED",
            }:
                return
        if (
            allow_text
            and text
            and (
                method != "search_snippets"
                or sum(s[2] == method for s in self.sources) < 5
            )
        ):
            self.sources.append((url, text, method))
        raw = extract_contacts_from_text(text, country=self.job.country)
        raw.update({k: v for k, v in (structured or {}).items() if v})
        items = list(raw.items())
        primary = None
        if "phone" in self.wanted:
            # Secondary numbers need an independent source before they can win.
            primary = normalize_field(
                "phone", raw.get("phone"), country=self.job.country
            )
            numbers = dict.fromkeys(phone_candidates(text, self.job.country))
            items.extend(("phone", n) for n in list(numbers)[:5] if n != primary)
        for k, value in items:
            if k not in ENRICHABLE_FIELDS or k in ("website", "domain"):
                continue
            val = normalize_field(
                k, value, country=self.job.country, company_name=self.job.company_name
            )
            if not val:
                continue
            secondary = k == "phone" and k in self.wanted and val != primary
            trusted = method != "search_snippets"
            evidence = FieldEvidence(
                value=val,
                source_url=url,
                snippet=str(value) if self.v2 else str(value)[:180],
                method=method,
                confidence=0.72 if secondary or not trusted else 0.88,
            )
            claim(self, k, evidence, str(value))
            if k == "phone" and phone_contradicts_country(val, self.job.country):
                continue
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
            if not resolve(ev.source_url).canonical_url:
                self.urls.append(asdict(resolve(ev.source_url)))
                continue
            claim(self, k, ev)
            existing = self.filled.get(k)
            if existing and existing.value != ev.value and k != "description":
                self.conflicts.append(
                    FieldConflict(
                        field=k,
                        existing_value=existing.value,
                        candidate_value=ev.value,
                        source_url=ev.source_url,
                        snippet=ev.snippet,
                    )
                )
                if existing.method == "search_snippets" and ev.method == "structured":
                    self.filled.pop(k)
            merge_evidence(
                self.filled, self.conflicts, self.original, {k: ev}, self.notes
            )
