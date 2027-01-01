"""
robots.txt check: before the harness fetches a page, it asks the site's
robots.txt if our bot is allowed. Disallowed pages are skipped and reported.
"""

import urllib.request
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

from harness import config, public_only

_cache = {}


def parser_for(url):
    parsed = urlparse(url)
    base = parsed.scheme + "://" + parsed.netloc
    if base in _cache:
        return _cache[base]

    robots = RobotFileParser()
    robots_url = base + "/robots.txt"
    try:
        request = urllib.request.Request(robots_url, headers={"User-Agent": config.USER_AGENT})
        with public_only.opener.open(request, timeout=20) as response:
            text = response.read().decode("utf-8", errors="replace")
        robots.parse(text.splitlines())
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
