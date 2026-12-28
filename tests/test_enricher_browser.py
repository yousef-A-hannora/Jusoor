"""Website fallback tests use synthetic HTTP responses and no external network."""

from unittest.mock import Mock

import pytest
from requests import Response

from agents.enricher.integrations import fetcher
from agents.enricher.workflow.adaptive import AdaptivePipeline
from agents.enricher.workflow.extractor import LLMFieldExtractor
from shared.schemas.enrichment_schemas import EnrichmentJob

URL = "https://nilepack.eg/"
SHELL = '<div id="app">Loading...</div><script src="/app.js"></script>'
RENDERED = """<main>Nile Pack in Cairo makes cartons.</main>
<a href="tel:+201001234567">Call us</a><a href="/contact">Contact</a>"""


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
