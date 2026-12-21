"""
Small HTTP helper for APIs and bulk downloads (JSON in, JSON out).
Web pages use Scrapling MCP; APIs return JSON, so plain HTTP is enough.
"""

import json
import time
import urllib.error
import urllib.parse
import urllib.request

from harness import config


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
        request = urllib.request.Request(url, data=data, headers=all_headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            # 4xx (except 429) will not get better by retrying
            if error.code != 429 and error.code < 500:
                text = error.read().decode("utf-8", errors="replace")[:300]
                return error.code, {"error": text}
            if attempt >= retries:
                return error.code, {"error": "gave up after retries"}
        except (urllib.error.URLError, TimeoutError) as error:
            if attempt >= retries:
                return 0, {"error": str(error)}
        time.sleep(config.DELAY_SECONDS * attempt * 3)
        attempt = attempt + 1
