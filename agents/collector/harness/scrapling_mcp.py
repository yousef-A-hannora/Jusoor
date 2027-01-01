"""
Bridge to the Scrapling MCP server.

The harness is an MCP *client*: it starts `scrapling mcp` (stdio transport)
and calls Scrapling's tools by name, exactly like Claude would:

    make_request        plain HTTP (no JavaScript)        -> every page by default
    browser_fetch_once  browser rendering                 -> only for JavaScript pages
                        (fetch: browser in sources.yaml), never to get past a block

Our honest-scraping settings are applied on every call:
    - our own User-Agent (JusoorResearchBot), no fake browser identity
      (impersonate=None, stealthy_headers=False, google_search=False)
    - solve_cloudflare is always False: if a site shows a challenge or
      blocks us, we stop and report it. We never bypass bot protection.
    - a delay between two requests to the same website
"""

import asyncio
import json
import time
from urllib.parse import urlencode, urlparse

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from harness import config

# Always a block page
STRONG_BLOCK_MARKERS = [
    "cf-challenge",
    "challenge-platform",
    "attention required! | cloudflare",
    "<title>just a moment...</title>",
]
# Only a block page when the page is short (many normal pages load reCAPTCHA)
WEAK_BLOCK_MARKERS = ["captcha", "access denied", "request blocked"]


def looks_blocked(status, html):
    if status in (401, 403, 429, 503):
        return True
    lower = html.lower()
    for marker in STRONG_BLOCK_MARKERS:
        if marker in lower[:20000]:
            return True
    if len(html) < 15000:
        for marker in WEAK_BLOCK_MARKERS:
            if marker in lower:
                return True
    return False


class ScraplingClient:
    """Use with: async with ScraplingClient() as client: ..."""

    def __init__(self):
        self.last_hit = {}        # host -> time of last request
        self.calls = 0
        self._stdio = None
        self._session = None
        self._browser_session = None

    async def __aenter__(self):
        params = StdioServerParameters(
            command=config.SCRAPLING_MCP_COMMAND,
            args=config.SCRAPLING_MCP_ARGS,
        )
        self._stdio = stdio_client(params)
        read, write = await self._stdio.__aenter__()
        self._session = ClientSession(read, write)
        await self._session.__aenter__()
        await self._session.initialize()
        return self

    async def _open_browser(self):
        """One stealthy browser for the whole client; falls back to browser_fetch_once."""
        try:
            result = await self._session.call_tool("browser_open", {
                "headless": True,
                "useragent": config.USER_AGENT,
            })
            data = getattr(result, "structured_content", None)
            if data is None:
                data = getattr(result, "structuredContent", None)
            if not data:
                text = ""
                for part in result.content:
                    text = text + getattr(part, "text", "")
                data = json.loads(text)
            self._browser_session = data.get("session_id")
        except Exception:
            self._browser_session = None

    async def __aexit__(self, exc_type, exc, tb):
        if self._browser_session:
            try:
                await self._session.call_tool("close_session", {"session_id": self._browser_session})
            except Exception:
                pass
        if self._session is not None:
            await self._session.__aexit__(exc_type, exc, tb)
        if self._stdio is not None:
            await self._stdio.__aexit__(exc_type, exc, tb)

    async def list_tools(self):
        result = await self._session.list_tools()
        names = []
        for tool in result.tools:
            names.append(tool.name)
        return names

    async def _wait_politely(self, url):
        host = urlparse(url).netloc
        last = self.last_hit.get(host)
        if last is not None:
            passed = time.time() - last
            if passed < config.DELAY_SECONDS:
                await asyncio.sleep(config.DELAY_SECONDS - passed)
        self.last_hit[host] = time.time()

    async def _call(self, tool_name, arguments):
        self.calls = self.calls + 1
        # A hung MCP call must not stall the crawl forever (seen: one fetch
        # blocked the whole run for 3+ hours). Cap every call.
        result = await asyncio.wait_for(
            self._session.call_tool(tool_name, arguments),
            timeout=config.TIMEOUT_SECONDS * 4)
        # MCP SDK v2 uses snake_case (is_error, structured_content); v1 used camelCase
        is_error = getattr(result, "is_error", None)
        if is_error is None:
            is_error = getattr(result, "isError", False)
        if is_error:
            message = ""
            for part in result.content:
                message = message + getattr(part, "text", "")
            return {"status": 0, "url": arguments.get("url", ""), "html": "", "error": message[:500]}

        data = getattr(result, "structured_content", None)
        if data is None:
            data = getattr(result, "structuredContent", None)
        if not data:
            text = ""
            for part in result.content:
                text = text + getattr(part, "text", "")
            data = json.loads(text)
        content = data.get("content") or []
        html = "\n".join(content)
        return {"status": data.get("status", 0), "url": data.get("url", ""), "html": html, "error": ""}

    async def fetch(self, url, params=None, wait_selector=None, use_browser=False, timeout=None):
        """Fetch one page and return {status, url, html, error, blocked, via}. Honest mode only.
        timeout: seconds for this site (sources' `timeout`), default TIMEOUT_SECONDS."""
        timeout = timeout or config.TIMEOUT_SECONDS
        await self._wait_politely(url)
        if params:
            url = url + ("&" if "?" in url else "?") + urlencode(params)
        if use_browser:
            tool = "browser_fetch_once"
            arguments = {
                "url": url,
                "extraction_type": "html",
                "main_content_only": False,
                "useragent": config.USER_AGENT,
                "google_search": False,
                "solve_cloudflare": False,
                "disable_resources": True,
                "network_idle": True,
                "timeout": timeout * 1000,
            }
            if wait_selector:
                arguments["wait_selector"] = wait_selector
        else:
            tool = "make_request"
            arguments = {
                "url": url,
                "extraction_type": "html",
                "main_content_only": False,
                "impersonate": None,
                "stealthy_headers": False,
                "headers": {"User-Agent": config.USER_AGENT, "Accept-Language": "ar,en;q=0.8"},
                "timeout": timeout,
                "retries": 1,
            }

        try:
            page = await self._call(tool, arguments)
        except Exception as error:
            page = {"status": 0, "url": url, "html": "", "error": str(error)[:500]}

        page["via"] = "scrapling_mcp:" + tool
        page["blocked"] = looks_blocked(page["status"], page["html"])
        return page


def run_async(coroutine):
    return asyncio.run(coroutine)
