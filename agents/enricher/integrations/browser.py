"""Render a public company page in a short-lived Scrapling browser."""

from urllib.parse import urldefrag, urlsplit

from requests import RequestException

from agents.enricher.integrations.transport import public_session
from agents.enricher.rules.urls import resolve


def render_website(url: str, *, user_agent: str, timeout: int, max_bytes: int) -> str:
    from scrapling.fetchers import StealthyFetcher

    target = urldefrag(url).url
    if not resolve(target).canonical_url:
        return ""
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
            # Forward through the same pinned transport as the HTTP fetcher.
            # Never let the browser follow a redirect or resolve the host itself.
            try:
                http.cookies.clear()
                with http.get(
                    request.url, headers={"User-Agent": user_agent}, timeout=timeout,
                    allow_redirects=False, stream=True,
                ) as reply:
                    if not 200 <= reply.status_code < 300:
                        return route.abort()
                    body = bytearray()
                    for chunk in reply.iter_content(16384):
                        body.extend(chunk)
                        if len(body) > max_bytes:
                            return route.abort()
                    headers = {
                        key: value for key, value in reply.headers.items()
                        if key.lower() not in {"content-encoding", "content-length", "transfer-encoding", "set-cookie"}
                    }
                    return route.fulfill(status=reply.status_code, headers=headers, body=bytes(body))
            except RequestException:
                return route.abort()

        page.route("**/*", restrict)
        page.route_web_socket("**/*", lambda socket: socket.close())

    with public_session() as http:
        response = StealthyFetcher.fetch(
            target,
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
