"""
robots.txt check: before the harness fetches a page, it asks the site's
robots.txt if our bot is allowed. Disallowed pages are skipped and reported.
"""

from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

from harness import config
from shared.url_safety import fetch as safe_fetch

_cache = {}


def parser_for(url):
    parsed = urlparse(url)
    base = parsed.scheme + "://" + parsed.netloc
    if base in _cache:
        return _cache[base]

    robots = RobotFileParser()
    robots_url = base + "/robots.txt"
    try:
        response = safe_fetch(robots_url, headers={"User-Agent": config.USER_AGENT}, timeout=20,
                              max_bytes=256_000, expected_content_types=("text/plain", "text/html"))
        robots.parse(response.text.splitlines() if response.status == 200 else [])
    except Exception:
        # no robots.txt (or unreachable) = no rules = allowed
        robots.parse([])
    _cache[base] = robots
    return robots


def allowed(url):
    return parser_for(url).can_fetch(config.USER_AGENT, url)


def crawl_delay(url):
    delay = parser_for(url).crawl_delay(config.USER_AGENT)
    if delay is None:
        return 0
    return float(delay)
