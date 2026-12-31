import asyncio
import os

# Set before importing Scrapling fetchers.
os.environ.setdefault("SCRAPLING_INTERNAL_REQUESTS", "0")

from collections import deque
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

from scrapling.parser import Selector

from agents.profiler.keywords import KeywordsEnums
from shared.schemas.input_schemas import SourceDocument
from shared.config import get_settings
from shared.url_safety import fetch as safe_fetch


class _SafePage:
    def __init__(self, response):
        self.status = response.status
        self.headers = response.headers
        self.body = response.body
        self._selector = Selector(content=response.text, url=response.url)

    def css(self, query):
        return self._selector.css(query)

    def get_all_text(self, **kwargs):
        return self._selector.get_all_text(**kwargs)

class ScraplingWebsiteScraper:

    def __init__(
        self,
        max_pages: int,
        timeout: int | None = None,
        max_response_bytes: int | None = None,
        max_text_per_page: int | None = None,
        request_delay: float | None = None,
    ):
        settings = get_settings()
        self.max_pages = max_pages if max_pages is not None else settings.max_pages
        self.timeout = timeout if timeout is not None else settings.timeout
        self.max_response_bytes = max_response_bytes if max_response_bytes is not None else settings.max_response_bytes
        self.max_text_per_page = max_text_per_page if max_text_per_page is not None else settings.max_text_per_page
        self.request_delay = request_delay if request_delay is not None else settings.request_delay

        self.user_agent = "CompanyProfilerBot/1.0"

    # URL normalization
    @staticmethod
    def normalize_url(url: str) -> str:

        url = url.strip()

        if not url.startswith(("http://", "https://")):
            url = f"https://{url}"

        parts = urlsplit(url)

        if parts.scheme not in ("http", "https"):
            raise ValueError("Only HTTP and HTTPS URLs are supported.")

        if not parts.hostname:
            raise ValueError("Invalid website URL.")

        if parts.username or parts.password:
            raise ValueError("URLs containing credentials are not allowed.")

        if parts.port not in (None, 80, 443):
            raise ValueError("Non-standard website ports are not allowed.")

        return urlunsplit((
            parts.scheme,
            parts.netloc.lower(),
            parts.path or "/",
            parts.query,
            "",
        ))

    @staticmethod
    def assert_public_host(host: str) -> None:
        from shared.url_safety import validate_url
        authority = f"[{host}]" if ":" in host and not host.startswith("[") else host
        validate_url(f"https://{authority}/")

    async def _safe_get(
        self,
        url: str,
        *,
        max_redirects: int = 5,
        headers: dict | None = None,
    ):
        """Fetch URL following redirects manually so every hop is SSRF-validated."""
        current = url
        req_headers = headers or {"User-Agent": self.user_agent}
        for _ in range(max_redirects + 1):
            current = self.normalize_url(current)
            host = urlsplit(current).hostname
            if not host:
                raise ValueError("Invalid website hostname.")
            response = await asyncio.to_thread(
                safe_fetch,
                current,
                timeout=self.timeout,
                max_bytes=self.max_response_bytes,
                expected_content_types=("text/html", "application/xhtml+xml", "text/plain", "application/xml", "text/xml"),
                max_redirects=max_redirects,
                headers=req_headers,
            )
            return response.url, _SafePage(response)
        raise ValueError("Too many redirects")

    @staticmethod
    def belongs_to_site(host: str, root_host: str) -> bool:

        host = host.lower().rstrip(".")
        root_host = root_host.lower().rstrip(".")

        root_host = root_host.removeprefix("www.")

        return (
            host == root_host
            or host == f"www.{root_host}"
            or host.endswith(f".{root_host}")
        )

    # Robots.txt
    async def get_robots_parser(
        self,
        start_url: str,
    ) -> RobotFileParser:

        parts = urlsplit(start_url)

        robots_url = f"{parts.scheme}://{parts.netloc}/robots.txt"

        parser = RobotFileParser()
        parser.set_url(robots_url)

        try:
            _final_url, response = await self._safe_get(robots_url)

            if response.status == 200:
                robots_text = response.body[:self.max_response_bytes].decode(
                    "utf-8",
                    errors="ignore",
                )

                parser.parse(robots_text.splitlines())

            elif response.status in (401, 403) or response.status >= 500:
                # Fail closed when access is explicitly denied or
                # the robots policy cannot reliably be obtained.
                parser.parse([
                    "User-agent: *",
                    "Disallow: /",
                ])

            else:
                # For example, robots.txt does not exist (404).
                parser.parse([])

        except Exception:
            parser.parse([
                "User-agent: *",
                "Disallow: /",
            ])

        return parser

    # Page prioritization
    def score_url(self, url: str, anchor_text: str = "") -> int:

        parts = urlsplit(url)

        candidate = (
            parts.path + " " + anchor_text
        ).lower()

        if any(
            keyword in candidate
            for keyword in KeywordsEnums.EXCLUDED_KEYWORDS.value
        ):
            return -1

        if any(
            parts.path.lower().endswith(ext)
            for ext in KeywordsEnums.EXCLUDED_EXTENSIONS.value
        ):
            return -1

        score = sum(
            2 for keyword in KeywordsEnums.BUSINESS_KEYWORDS.value
            if keyword in candidate
        )

        return score


    def extract_links(
        self,
        page,
        current_url: str,
        root_host: str,
    ) -> list[str]:

        candidates = []

        for anchor in page.css("a"):

            href = anchor.attrib.get("href", "").strip()

            if not href:
                continue

            absolute_url = urljoin(current_url, href)

            try:
                normalized = self.normalize_url(absolute_url)

            except ValueError:
                continue

            parts = urlsplit(normalized)

            if not self.belongs_to_site(
                parts.hostname or "",
                root_host,
            ):
                continue

            anchor_text = " ".join(
                anchor.css("::text").getall()
            )

            score = self.score_url(normalized, anchor_text)

            if score > 0:
                candidates.append((score, normalized))

        # Highest scoring business pages first.
        candidates.sort(key=lambda item: item[0], reverse=True)

        return [url for _, url in candidates]


    async def scrape(
        self,
        website_url: str,
    ) -> tuple[list[SourceDocument], list[str]]:

        start_url = self.normalize_url(website_url)

        start_host = urlsplit(start_url).hostname

        if not start_host:
            raise ValueError("Invalid website hostname.")

        # Validate the initial host before making any request.
        await asyncio.to_thread(
            self.assert_public_host,
            start_host,
        )

        root_host = start_host.removeprefix("www.")

        robots = await self.get_robots_parser(start_url)

        queue = deque([start_url])

        visited: set[str] = set()

        documents: list[SourceDocument] = []

        warnings: list[str] = []

        while queue and len(documents) < self.max_pages:

            current_url = queue.popleft()

            if current_url in visited:
                continue

            visited.add(current_url)

            if not robots.can_fetch(self.user_agent, current_url):
                continue

            try:
                current_host = urlsplit(current_url).hostname

                if not current_host:
                    continue

                if not self.belongs_to_site(current_host, root_host):
                    continue

                final_url, response = await self._safe_get(
                    current_url,
                    max_redirects=5,
                    headers={"User-Agent": self.user_agent},
                )
                final_host = urlsplit(final_url).hostname or ""
                if not self.belongs_to_site(final_host, root_host):
                    continue
                current_url = final_url

                if response.status != 200:
                    warnings.append(
                        f"HTTP {response.status}: {current_url}"
                    )
                    continue

                content_type = str(
                    response.headers.get("content-type", "")
                ).lower()

                if content_type and not any(
                    allowed in content_type
                    for allowed in (
                        "text/html",
                        "application/xhtml+xml",
                    )
                ):
                    continue

                if len(response.body) > self.max_response_bytes:
                    warnings.append(
                        f"Page exceeded size limit: {current_url}"
                    )
                    continue

                title = (
                    response.css("title::text").get("")
                    or current_url
                ).strip()

                description = response.css(
                    'meta[name="description"]::attr(content)'
                ).get("")

                # Remove irrelevant HTML elements while extracting text.
                page_text = response.get_all_text(
                    ignore_tags=(
                        "script",
                        "style",
                        "noscript",
                        "svg",
                    )
                )

                page_text = " ".join(page_text.split())

                page_text = page_text[:self.max_text_per_page]

                if description:
                    page_text = (
                        f"Meta description: {description}\n\n"
                        f"{page_text}"
                    )

                if page_text:
                    documents.append(
                        SourceDocument(
                            url=current_url,
                            title=title,
                            text=page_text,
                        )
                    )

                # Discover relevant internal pages.
                links = self.extract_links(
                    response,
                    current_url,
                    root_host,
                )

                for link in links:
                    if link not in visited and link not in queue:
                        queue.append(link)

                # Keep requests reasonably spaced.
                await asyncio.sleep(self.request_delay)

            except Exception as exc:
                warnings.append(
                    f"Could not scrape {current_url}: {exc!s}"
                )

        return documents, warnings
