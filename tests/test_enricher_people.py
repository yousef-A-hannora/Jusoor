"""The enricher keeps the decision makers that a company's own website names. No internet: the pages are stand-ins."""

import pytest

from agents.enricher.adaptive import AdaptivePipeline
from agents.enricher.tools.fetcher import FetchedPage, extract_structured
from agents.enricher.tools.search import SearchResponse
from shared.config import use_collector
from shared.schemas.enrichment_schemas import EnrichmentJob

use_collector()
from harness.collector import people  # noqa: E402

HOME = """<html><head><title>Nile Valves | Cairo</title><meta name="description" content="Nile Valves makes steel valves for water
networks and refineries in Egypt."></head><body><h1>Nile Valves</h1><p>Nile Valves, Cairo, Egypt. We make steel valves. Call
+20223456780</p><a href="/our-team">Our team</a> <a href="/contact">Contact</a>{extra}</body></html>"""
CEO = """<script type="application/ld+json">{"@context":"https://schema.org","@type":"Organization","name":"Nile Valves",
"url":"https://nilevalves.com","founder":{"@type":"Person","name":"Mona Adel","jobTitle":"Founder"}}</script>"""
TEAM = """<html><body><h1>Our team</h1><script type="application/ld+json">{"@type":"Person","name":"Omar Saleh",
"jobTitle":"Purchasing Manager","email":"omar@nilevalves.com","worksFor":{"@type":"Organization","name":"Nile Valves",
"url":"https://nilevalves.com"}}</script></body></html>"""


class Pages:
    def __init__(self, pages):
        self.pages, self.opened = pages, []

    def fetch(self, url, *, country=None, check_robots=True):
        self.opened.append(url)
        html = self.pages.get(url.rstrip("/"))
        if html is None:
            return FetchedPage(url=url, final_url=url, status=404, error="http_404")
        meta, structured, links = extract_structured(html, url, country=country)
        return FetchedPage(url=url, final_url=url, status=200, html=html, text=html, meta=meta, structured=structured, contact_links=links)


class NoModel:
    available = False

    class session:
        usage = __import__("collections").Counter()


class NoSearch:
    def search(self, query, **_):
        return SearchResponse(query=query, unavailable=True, error="down")


def enrich(pages, **company):
    known = {"company_name": "Nile Valves", "country": "EG", "phone": "+20223456780", "industry": "Industrial Machinery",
             "website": "https://nilevalves.com", "domain": "nilevalves.com", **company}
    fetcher = Pages(pages)
    pipeline = AdaptivePipeline(search_tool=NoSearch(), fetcher=fetcher, extractor=NoModel(), social_tool=type("S", (), {
        "lookup": lambda self, *a, **k: (type("R", (), {"skipped_reason": "off", "url": None, "text": None})(), [])})())
    job = EnrichmentJob(company_id=1, company_key="d:nilevalves.com|EG", company_name=known["company_name"], country="EG", city="Cairo",
                        known=known, missing_fields=["description"], tier="silver", dry_run=True)
    return pipeline.enrich(job), fetcher


def test_people_of_the_home_page_and_the_team_page_each_with_its_page():
    result, fetcher = enrich({"https://nilevalves.com": HOME.replace("{extra}", CEO),
                              "https://nilevalves.com/our-team": TEAM})
    assert {(p["full_name"], p["source_url"].rstrip("/")) for p in result.people} == {
        ("Mona Adel", "https://nilevalves.com"), ("Omar Saleh", "https://nilevalves.com/our-team")}
    assert result.filled["description"].value, "the fields are found as before"


def test_only_one_extra_page_is_opened_and_only_on_the_same_site():
    _, fetcher = enrich({"https://nilevalves.com": HOME.replace("{extra}", '<a href="/leadership">Leadership</a>'
                         '<a href="https://other.com/our-team">Our team</a>'), "https://nilevalves.com/our-team": TEAM})
    assert [u for u in fetcher.opened if "team" in u or "leadership" in u] == ["https://nilevalves.com/our-team"]


def test_a_website_of_another_company_gives_no_people():
    other = HOME.replace("{extra}", CEO).replace("Nile Valves", "Delta Pumps").replace("+20223456780", "+20229999999")
    result, fetcher = enrich({"https://nilevalves.com": other.replace("Cairo", "Giza"), "https://nilevalves.com/our-team": TEAM})
    assert result.people == [] and not any("our-team" in u for u in fetcher.opened)


def test_a_page_that_breaks_the_reader_does_not_lose_the_fields(monkeypatch):
    def breaks(html, url):
        raise ValueError("bad html")
    monkeypatch.setattr(people, "extract", breaks)
    result, _ = enrich({"https://nilevalves.com": HOME.replace("{extra}", "")})
    assert result.people == [] and result.filled["description"].value


class Conn:
    def __init__(self):
        self.rows = []

    def execute(self, sql, args=()):
        if "INSERT INTO core.decision_makers" in sql:
            self.rows.append(args)
        return self

    def fetchone(self):
        return None


@pytest.mark.parametrize("given,kept", [("https://nilevalves.com/our-team", "https://nilevalves.com/our-team"),
                                        (None, "https://nilevalves.com/"), ("javascript:x", "https://nilevalves.com/")])
def test_a_person_is_saved_with_the_page_that_names_them(given, kept):
    conn = Conn()
    person = {"full_name": "Omar Saleh", "job_title": "Purchasing Manager", **({"source_url": given} if given else {})}
    people.save(conn, {"company_key": "k", "company_name": "Nile Valves", "domain": "nilevalves.com", "country": "EG"}, [person],
                "agent4_enrichment", "https://nilevalves.com/")
    assert conn.rows[0][-1] == kept


@pytest.mark.parametrize("name,title,clean_name,clean_title", [
    ("Meet Abdullah ALZahrani", "Founder & Managing Director", "Abdullah ALZahrani", "Founder & Managing Director"),
    ("Anna Richmond", "[ Marketing Manager ]", "Anna Richmond", "Marketing Manager"),
    ("Meeta Sharma", "CEO (Egypt)", "Meeta Sharma", "CEO (Egypt)")])
def test_words_of_the_page_are_not_part_of_the_name_or_title(name, title, clean_name, clean_title):
    row = people.clean({"full_name": name, "job_title": title}, {"company_name": "X", "domain": "x.com", "country": "EG"})
    assert (row["full_name"], row["job_title"]) == (clean_name, clean_title)
