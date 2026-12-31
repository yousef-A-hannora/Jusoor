"""
Small HTTP helper for APIs and bulk downloads (JSON in, JSON out).
Web pages use Scrapling MCP; APIs return JSON, so plain HTTP is enough.
"""

import json
import time
import urllib.parse

from harness import config
from shared.url_safety import fetch as safe_fetch


def request_json(url, method="GET", params=None, body=None, headers=None, form=None, timeout=60, retries=3):
    if params:
        url = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    all_headers = {"User-Agent": config.USER_AGENT, "Accept": "application/json"}
    if headers:
        for name in headers:
            all_headers[name] = headers[name]

    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        all_headers["Content-Type"] = "application/json"
    elif form is not None:
        data = urllib.parse.urlencode(form).encode("utf-8")
        all_headers["Content-Type"] = "application/x-www-form-urlencoded"

    attempt = 1
    while True:
        try:
            response = safe_fetch(url, method=method, body=data, headers=all_headers, timeout=timeout,
                                  max_bytes=2_000_000, expected_content_types=("application/json", "text/plain"))
        except Exception as error:
            if attempt >= retries:
                return 0, {"error": str(error)[:300]}
        else:
            if response.status < 400:
                try:
                    return response.status, json.loads(response.text)
                except ValueError:
                    return response.status, {"error": "invalid JSON response"}
            # 4xx (except 429) will not get better by retrying.
            if response.status != 429 and response.status < 500:
                return response.status, {"error": response.text[:300]}
            if attempt >= retries:
                return response.status, {"error": "gave up after retries"}
        time.sleep(config.DELAY_SECONDS * attempt * 3)
        attempt = attempt + 1
