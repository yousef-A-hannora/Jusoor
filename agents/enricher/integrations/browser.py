"""Render a public company page in a short-lived Scrapling browser."""

from urllib.parse import urldefrag, urlsplit


def render_website(url: str, *, user_agent: str, timeout: int, max_bytes: int) -> str:
    from scrapling.fetchers import StealthyFetcher

    from agents.enricher.rules.urls import public_addresses, resolve

    target = urldefrag(url).url
    if not resolve(target).canonical_url:
        return ""
    host = urlsplit(target).hostname
    public_addresses(host, 443 if target.startswith("https:") else 80)
    origin = urlsplit(target)

    def setup(page):
        def restrict(route):
            request = route.request
            dest = urlsplit(request.url)
            same_origin = (dest.scheme, dest.netloc) == (origin.scheme, origin.netloc)
            if request.method != "GET" or not same_origin:
                return route.abort()
            if request.resource_type == "document":
                if request.frame != page.main_frame or request.url != target:
                    return route.abort()
            elif request.resource_type not in {"script", "fetch", "xhr"}:
                return route.abort()
            return route.fallback()

        page.route("**/*", restrict)

    response = StealthyFetcher.fetch(
        url,
        headless=True,
        useragent=user_agent,
        timeout=timeout * 1000,
        retries=1,
        page_setup=setup,
        network_idle=True,
        solve_cloudflare=False,
        google_search=False,
        additional_args={"service_workers": "block"},
    )
    if response.status != 200 or urldefrag(response.url).url != target:
        return ""
    html = response.html_content
    return html if len(html.encode("utf-8")) <= max_bytes else ""
