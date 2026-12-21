"""Fetch one page in honest mode (harness/scrapling_mcp.py): HTTP first; a browser only for pages that need
JavaScript and show no block. A blocked page is returned as blocked: the caller stops the site."""

import re

import lxml.html

APP_ROOTS = re.compile(r"<div[^>]+id=[\"'](root|app|__next|__nuxt|svelte)[\"'][^>]*>\s*</div>", re.I)
ENABLE_JS = re.compile(r"(enable|turn on)\s+javascript|requires javascript|javascript is (required|disabled)", re.I)


# Bot checks that answer with status 200 (looks_blocked in harness/scrapling_mcp.py catches the usual ones)
CHALLENGE_TITLE = re.compile(r"<title>\s*(verify your access|verifying you are human|checking your browser|"
                             r"just a moment|access denied|attention required|security check|ddos protection|"
                             r"are you a robot|bot verification)", re.I)


def is_challenge(html):
    return bool(html) and bool(CHALLENGE_TITLE.search(html[:20000]))


BLOCK_KINDS = {401: "login_required", 403: "forbidden", 429: "rate_limited", 503: "unavailable_or_challenge"}


def block_kind(page):
    """What kind of block a blocked page is: a CAPTCHA / bot-check page, or the HTTP status. A blocked page with
    another status (200, 202, 404 ...) was caught by its bot-check markers (looks_blocked): a challenge page."""
    if is_challenge(page.get("html", "")):
        return "captcha_challenge"
    return BLOCK_KINDS.get(page.get("status"), "captcha_challenge")


def visible_text_length(html):
    try:
        doc = lxml.html.fromstring(html)
    except (ValueError, lxml.etree.ParserError):
        return 0
    for node in doc.xpath("//script|//style|//noscript|//template"):
        node.drop_tree()
    return len(re.sub(r"\s+", " ", doc.text_content() or "").strip())


def needs_js(html):
    """An empty JavaScript app shell, not a normal page."""
    if not html:
        return False
    text = visible_text_length(html)
    if text >= 400:
        return False
    if APP_ROOTS.search(html) or ENABLE_JS.search(html):
        return True
    return text < 80 and html.lower().count("<script") >= 3


async def fetch(client, url, browser=False, timeout=None):
    page = await client.fetch(url, use_browser=browser, timeout=timeout)
    if not page["blocked"] and is_challenge(page.get("html", "")):
        page["blocked"] = True
    return page
