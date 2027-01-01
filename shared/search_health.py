"""Is our web search (SearXNG) worth asking? It is asked for companies whose website we know.

An engine that does not want us often sends unrelated pages instead of an error. On 2026-12-29 "plastic factory
Egypt" began to return Microsoft and FBI pages, and the collector stored such sites as companies for days. So
before searching, every service calls `problem()`; the answer is kept a while, so the check stays cheap.
"""

import json
import logging
import threading
import time
import urllib.parse
import urllib.request

logger = logging.getLogger("jusoor.search")

KNOWN = [
    ("Talaat Moustafa Group Egypt", "talaatmoustafa.com"),
    ("Elsewedy Electric Egypt", "elsewedyelectric.com"),
    ("Edita Food Industries Egypt", "edita.com.eg"),
    ("Juhayna Food Industries", "juhayna.com"),
    ("Almarai Saudi Arabia", "almarai.com"),
    ("SABIC Saudi Arabia", "sabic.com"),
    ("Emaar Properties Dubai", "emaar.com"),
    ("Agthia Group Abu Dhabi", "agthia.com"),
    ("Agility Logistics Kuwait", "agility.com"),
    ("Zain Kuwait", "zain.com"),
]
NEEDED = 6              # of the 10. A working engine found 16 of 20 (2026-12-29), the broken one 3 of 10 (2026-12-31)
GOOD_FOR = 1800.0       # seconds an answer is kept
BAD_FOR = 3600.0        # a refused engine needs rest, not more questions
DOWN_FOR = 60.0         # the container is starting
PAUSE = 1.5             # between two questions
NOT_REACHABLE = "not reachable"

_lock = threading.Lock()
_answers = {}           # base URL -> (kept until, problem or None)


def is_site(url, domain):
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host == domain or host.endswith("." + domain)


def ask(base, query, timeout=20):
    """The results of our own SearXNG. Its address comes from our settings, never from a user or a page, and is
    internal: shared.url_safety would refuse it."""
    url = base.rstrip("/") + "/search?" + urllib.parse.urlencode({"q": query, "format": "json"})
    request = urllib.request.Request(url, headers={"User-Agent": "JusoorSearchCheck/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read(2_000_000)).get("results") or []


def _check(base):
    found = 0
    for number, (query, domain) in enumerate(KNOWN):
        if number:
            time.sleep(PAUSE)
        try:
            found += any(is_site(str(r.get("url") or ""), domain) for r in ask(base, query))
        except Exception as error:
            if number == 0:
                logger.warning("web search is not reachable (%s)", type(error).__name__)
                return NOT_REACHABLE
        left = len(KNOWN) - number - 1
        if found >= NEEDED:
            return None
        if found + left < NEEDED:
            break
    logger.warning("WEB SEARCH IS BROKEN: found the website of only %d known companies (needs %d of %d); "
                   "no searches for %d minutes", found, NEEDED, len(KNOWN), BAD_FOR // 60)
    return f"unrelated results: only {found} known companies found, {NEEDED} of {len(KNOWN)} needed"


def problem(base):
    """None when the search can be used, else why not. Blocks up to about a minute when the kept answer is old."""
    base = base.rstrip("/")
    with _lock:
        until, answer = _answers.get(base, (0.0, None))
        if time.monotonic() >= until:
            answer = _check(base)
            keep = GOOD_FOR if answer is None else DOWN_FOR if answer == NOT_REACHABLE else BAD_FOR
            _answers[base] = (time.monotonic() + keep, answer)
        return answer


def ready(base):
    """Like problem(), for somebody a client waits for: never blocks. Without a fresh answer it is False, and the check runs
    in the background for the next one who asks."""
    base = base.rstrip("/")
    until, answer = _answers.get(base, (0.0, None))
    if time.monotonic() < until:
        return answer is None
    if not _lock.locked():
        threading.Thread(target=problem, args=(base,), daemon=True).start()
    return False


def mark_broken(base, reason):
    """A caller saw it break between two checks."""
    logger.warning("WEB SEARCH IS BROKEN: %s; no searches for %d minutes", reason, BAD_FOR // 60)
    with _lock:
        _answers[base.rstrip("/")] = (time.monotonic() + BAD_FOR, reason)


def forget():
    with _lock:
        _answers.clear()
