"""Website fallback tests use synthetic HTTP responses and no external network."""

import socket
from unittest.mock import Mock

import pytest
import requests
from requests import Response
from urllib3.exceptions import ReadTimeoutError

from agents.enricher.integrations import fetcher
from agents.enricher.integrations.search import SearchHit, SearchResponse
from agents.enricher.workflow.adaptive import AdaptivePipeline
from agents.enricher.workflow.extractor import LLMFieldExtractor
from shared.schemas.enrichment_schemas import EnrichmentJob

URL = "https://nilepack.eg/"
SHELL = '<div id="app">Loading...</div><script src="/app.js"></script>'
RENDERED = """<main>Nile Pack in Cairo makes cartons.</main>
<a href="tel:+201001234567">Call us</a><a href="/contact">Contact</a>"""


def run_site(client, pages=3):
    pipeline = AdaptivePipeline(
        search_tool=Mock(), social_tool=Mock(), fetcher=client,
        extractor=LLMFieldExtractor("", None, "test"), max_queries_per_lead=0, max_page_attempts=pages,
    )
    return pipeline.enrich(EnrichmentJob(
        company_id=1, company_name="Nile Pack", country="EG", city="Cairo",
        known={"website": URL}, missing_fields=["phone"], dry_run=True,
    ))


@pytest.mark.parametrize("failure,reason,recovery", [
    (requests.ConnectionError(socket.gaierror("lookup failed")), "dns_resolution_failure", "skip_host"),
    (requests.ConnectTimeout(), "connect_timeout", "retry_once"),
    (requests.ReadTimeout(), "read_timeout", "find_alternate_page"),
    (requests.ConnectionError(ReadTimeoutError(None, URL, "read")), "read_timeout", "find_alternate_page"),
    (requests.exceptions.SSLError("certificate"), "ssl_error", "skip_host"),
    (403, "http_403", "skip_host"),
    (404, "http_404", "find_alternate_page"),
    (429, "http_429", "defer_host"),
    ("", "empty_response", "find_alternate_page"),
    (SHELL, "javascript_required", "find_alternate_page"),
    ("robots", "robots_disallowed", "respect_robots"),
])
def test_trace_reports_fetch_cause_and_strategy(website, failure, reason, recovery):
    client, response, render = website
    if isinstance(failure, Exception):
        client.http.get.side_effect = failure
    elif isinstance(failure, int):
        response.status_code = failure
        response.headers["Retry-After"] = "120"
    elif failure == "robots":
        client._allowed_by_robots.return_value = False
    else:
        client.render_websites = False
        response._content = failure.encode()
    result = run_site(client)
    step = result.action_trace[0]
    event = step["fetch_events"][0]
    assert step["error_type"] == event["error_type"] == reason
    assert event["stage"] == ("robots" if failure == "robots" else "page")
    assert event["recovery"] == recovery
    assert not result.filled
    render.assert_not_called()
    if failure == 429:
        assert event["retry_after_seconds"] == 120
        assert client.fetch(URL + "contacts").failure_stage == "cooldown"
        assert client.http.get.call_count == 1
    if reason == "connect_timeout":
        assert client.http.get.call_count == 2
        assert result.action_trace[-1]["remaining_budget"]["page_attempts"] == 1
        assert result.action_trace[-1]["visited_domains"] == 1


def test_failed_robots_lookup_is_not_a_policy_denial(monkeypatch):
    client = fetcher.PoliteFetcher(site_delay_seconds=0)
    get = Mock(side_effect=requests.ReadTimeout())
    monkeypatch.setattr(client.http, "get", get)
    event = run_site(client).action_trace[0]["fetch_events"][0]
    assert (event["stage"], event["error_type"]) == ("robots", "read_timeout")
    assert get.call_count == 1 and get.call_args.args[0].endswith("/robots.txt")


def test_robots_http_error_stays_distinct_from_page_http_error(monkeypatch):
    client = fetcher.PoliteFetcher(site_delay_seconds=0)
    response = Response()
    response.status_code = 403
    monkeypatch.setattr(client.http, "get", Mock(return_value=response))
    event = run_site(client).action_trace[0]["fetch_events"][0]
    assert (event["stage"], event["http_status"], event["error_type"]) == ("robots", 403, "http_403")
    assert client.http.get.call_count == 1


def test_transport_preserves_dns_and_connection_failures(monkeypatch):
    from agents.enricher.integrations import transport

    client = fetcher.PoliteFetcher(site_delay_seconds=0)
    lookup = Mock(side_effect=socket.gaierror("unknown host"))
    monkeypatch.setattr(transport, "bounded_lookup", lookup)
    assert client.fetch(URL).failure_reason == "dns_resolution_failure"
    lookup.side_effect = None
    lookup.return_value = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("8.8.8.8", 443))]
    sock = Mock()
    sock.connect.side_effect = TimeoutError()
    monkeypatch.setattr(transport.socket, "socket", Mock(return_value=sock))
    assert client.fetch(URL).failure_reason == "connect_timeout"
    sock.close.assert_called_once()
    sock.connect.side_effect = ConnectionRefusedError()
    assert client.fetch(URL).failure_reason == "connection_error"


def test_connect_retry_respects_page_budget(website):
    client, _, _ = website
    client.http.get.side_effect = requests.ConnectTimeout()
    result = run_site(client, pages=1)
    assert client.http.get.call_count == 1
    assert result.stop_reason == "page_budget"


def test_connect_retry_success_charges_two_pages(website):
    client, response, _ = website
    response._content = RENDERED.encode()
    client.http.get.side_effect = [requests.ConnectTimeout(), response]
    result = run_site(client, pages=2)
    first, second = result.action_trace
    assert first["error_type"] == "connect_timeout"
    assert second["reason"] == "retry connect timeout" and second["error_type"] is None
    assert second["remaining_budget"]["page_attempts"] == 0
    assert result.filled["phone"].value == "+201001234567"


def test_missing_homepage_discovers_internal_contact_page(website):
    client, response, _ = website
    missing = Response()
    missing.status_code, missing.url = 404, URL
    response.url = URL + "contact"
    response._content = RENDERED.encode()
    client.http.get.side_effect = [missing, response]
    search = Mock()
    search.search.return_value = SearchResponse("test", [SearchHit(response.url, "Contact Nile Pack", "Cairo")])
    pipeline = AdaptivePipeline(
        search_tool=search, social_tool=Mock(), fetcher=client,
        extractor=LLMFieldExtractor("", None, "offline"), max_queries_per_lead=1, max_page_attempts=2,
    )
    result = pipeline.enrich(EnrichmentJob(
        company_id=1, company_name="Nile Pack", country="EG", city="Cairo",
        known={"website": URL}, missing_fields=["phone"], dry_run=True,
    ))
    assert result.action_trace[1]["reason"] == "find alternate page"
    assert result.queries_used[0].startswith("site:nilepack.eg")
    assert result.filled["phone"].source_url == response.url
    assert result.verification["website_verified"]


@pytest.fixture
def website(monkeypatch):
    client = fetcher.PoliteFetcher(render_websites=True, site_delay_seconds=0)
    response = Response()
    response.status_code = 200
    response.url = URL
    response.headers["Content-Type"] = "text/html"
    response._content = SHELL.encode()
    monkeypatch.setattr(client.http, "get", Mock(return_value=response))
    monkeypatch.setattr(client, "_allowed_by_robots", Mock(return_value=True))
    render = Mock(return_value=RENDERED)
    monkeypatch.setattr(fetcher, "render_website", render)
    return client, response, render


def test_render_reuses_extraction_and_domain_pacing(website, monkeypatch):
    client, response, render = website
    response._content = ('<meta name="description" content="Manufacturer of corrugated cartons">' + SHELL).encode()
    pace = Mock(wraps=client._pace)
    monkeypatch.setattr(client, "_pace", pace)
    result = client.fetch(URL, country="EG")
    assert result.browser_outcome == "rendered"
    assert result.structured["phone"] == "+201001234567"
    assert result.structured["description"] == "Manufacturer of corrugated cartons"
    assert result.contact_links == [URL + "contact"]
    assert pace.call_count == 2
    render.assert_called_once_with(URL, user_agent=client.user_agent, timeout=client.timeout, max_bytes=client.max_bytes)


@pytest.mark.parametrize("body", [
    "A simple static company page", SHELL + "Company information " * 20,
    SHELL + "sales@nilepack.eg", SHELL + '<a href="tel:+201001234567">Call</a>',
    SHELL + '<a href="/contact">Contact us</a>', SHELL + "Verify you are human",
    SHELL + '<input type="password">', '<script type="application/ld+json">{}</script>',
])
def test_no_browser_for_static_useful_or_restricted_content(website, body):
    client, response, render = website
    response._content = body.encode()
    client.fetch(URL)
    render.assert_not_called()


@pytest.mark.parametrize("status", [401, 403, 404, 429, 503])
def test_browser_never_retries_http_failures(website, status):
    client, response, render = website
    response.status_code = status
    assert client.fetch(URL).status == status
    render.assert_not_called()


def test_robots_checked_before_http_and_again_for_redirect(website):
    client, response, render = website
    client._allowed_by_robots.side_effect = [False, True, False]
    assert client.fetch(URL).blocked
    client.http.get.assert_not_called()
    response.url = URL + "private"
    client.fetch(URL)
    client._allowed_by_robots.assert_called_with(response.url)
    render.assert_not_called()


def test_skip_disabled_social_cross_domain_and_oversize(website):
    client, response, render = website
    client.render_websites = False
    client.fetch(URL)
    client.render_websites = True
    client.fetch(URL, check_robots=False)
    response.url = "https://unrelated.eg/"
    client.fetch(URL)
    response.url = URL
    client.max_bytes = len(SHELL) - 1
    client.fetch(URL)
    render.assert_not_called()


@pytest.mark.parametrize("rendered", ["", SHELL, "Access denied", '<input type="password">Sign in'])
def test_unhelpful_render_preserves_http(website, rendered):
    client, _, render = website
    render.return_value = rendered
    result = client.fetch(URL)
    assert result.html == SHELL
    assert result.browser_outcome == "no_improvement"


def test_missing_browser_is_nonfatal(website):
    client, _, render = website
    render.side_effect = ImportError("missing browser")
    page = client.fetch(URL)
    assert page.html == SHELL and not page.error
    assert page.browser_outcome == "error:ImportError"


@pytest.mark.parametrize("matched", [True, False])
def test_rendered_contact_still_requires_identity(website, matched):
    client, _, render = website
    if not matched:
        render.return_value = RENDERED.replace("Nile Pack in Cairo", "Other Brand in Paris")
    pipeline = AdaptivePipeline(
        search_tool=Mock(), social_tool=Mock(), fetcher=client,
        extractor=LLMFieldExtractor("", None, "test"), max_queries_per_lead=0,
    )
    result = pipeline.enrich(EnrichmentJob(
        company_id=1, company_name="Nile Pack", country="EG", city="Cairo",
        known={"website": URL}, missing_fields=["phone"], dry_run=True,
    ))
    assert "website_browser:rendered" in result.notes
    assert ("phone" in result.filled) == matched
    if not matched:
        assert f"identity_rejected: {URL}" in result.notes
