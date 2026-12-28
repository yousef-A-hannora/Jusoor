"""Calls to a client's Odoo with its API key. No module is installed in Odoo.

Odoo 19 and later: the JSON-2 API (/json/2/<model>/<method>). Odoo 14 to 18: JSON-RPC (/jsonrpc), the same calls as XML-RPC.
The address comes from the client, so it must be https on the public internet: a server that calls any address it is given
can be used to reach our own network. JUSOOR_ODOO_LOCAL=1 allows http and local addresses, for tests and own servers."""

import os
import re
from urllib.parse import urlsplit

import requests

from agents.profiler.scraper import ScraplingWebsiteScraper

TIMEOUT = 30


class OdooError(Exception):
    """Something the client can act on: a wrong address, key or right. `retry`: it may work later."""

    def __init__(self, message, retry=False):
        super().__init__(message)
        self.retry = retry


def local_allowed():
    return os.environ.get("JUSOOR_ODOO_LOCAL") == "1"


def clean_url(url):
    """'company.odoo.com/web#action=1' -> 'https://company.odoo.com'. Raises OdooError."""
    text = (url or "").strip()
    if "://" not in text:
        text = "https://" + text
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        raise OdooError("This is not a valid address.") from None
    if parts.scheme not in ("https", "http") or not parts.hostname or parts.username or parts.password:
        raise OdooError("This is not a valid address.")
    if parts.scheme == "http" and not local_allowed():
        raise OdooError("The address must start with https://, because your API key is sent to it.")
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    return f"{parts.scheme}://{host}" + (f":{port}" if port else "")


def check_host(url):
    if local_allowed():
        return
    try:
        ScraplingWebsiteScraper.assert_public_host(urlsplit(url).hostname)
    except ValueError as error:
        raise OdooError("This address cannot be reached from the internet: " + str(error)) from None


def readable(text):
    """The last line of an Odoo error, without its traceback."""
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    return re.sub(r"^[\w.]+(Error|Exception|Denied): ?", "", lines[-1])[:300] if lines else "unknown error"


class Odoo:
    def __init__(self, url, database, login, key):
        self.url, self.database, self.login, self.key = clean_url(url), database.strip(), login.strip(), key.strip()
        self.http = requests.Session()
        self.version = None
        self.uid = None

    # ------------------------------------------------------------ transport
    def _post(self, path, body, headers=None):
        check_host(self.url)
        try:
            # no redirects: the key must never travel to another address
            answer = self.http.post(self.url + path, json=body, headers={"User-Agent": "Jusoor", **(headers or {})},
                                    timeout=TIMEOUT, allow_redirects=False)
        except requests.RequestException as error:
            raise OdooError("Odoo does not answer: " + type(error).__name__, retry=True) from None
        if answer.is_redirect or answer.status_code in (301, 302, 303, 307, 308):
            raise OdooError("Odoo redirects to another address. Use the address you see after you log in.")
        if answer.status_code == 429 or answer.status_code >= 500 and "json" not in answer.headers.get("Content-Type", ""):
            raise OdooError(f"Odoo is busy or down (status {answer.status_code}).", retry=True)
        try:
            return answer.status_code, answer.json()
        except ValueError:
            raise OdooError(f"This address is not an Odoo server, or its API is closed (status {answer.status_code}).") from None

    def _rpc(self, service, method, *args):
        _, data = self._post("/jsonrpc", {"jsonrpc": "2.0", "method": "call", "id": 1,
                                         "params": {"service": service, "method": method, "args": list(args)}})
        if "error" in data:
            detail = data["error"].get("data") or {}
            name = detail.get("name", "")
            message = readable(detail.get("message") or data["error"].get("message"))
            if "database" in message and "does not exist" in message:
                raise OdooError("This Odoo has no database with this name.")
            raise OdooError(message, retry="OperationalError" in name or "Serialization" in name)
        return data.get("result")

    def connect(self):
        """Finds the version and checks the key. Returns the version's main number."""
        info = self._rpc_version()
        self.version = int(re.match(r"\D*(\d+)", str(info)).group(1))
        if self.version >= 19:
            try:
                context = self.call("res.users", "context_get")
            except OdooError as error:
                if "status 404" in str(error):
                    raise OdooError("This Odoo has no database with this name.") from None
                raise
            if not isinstance(context, dict):
                raise OdooError("Odoo refused the API key.")
        else:
            self.uid = self._rpc("common", "authenticate", self.database, self.login, self.key, {})
            if not self.uid:
                raise OdooError("Odoo refused the login. Check the database name, the email and the API key.")
        return self.version

    def _rpc_version(self):
        _, data = self._post("/web/webclient/version_info", {"jsonrpc": "2.0", "method": "call", "params": {}})
        try:
            return data["result"]["server_version_info"][0]
        except (KeyError, TypeError, IndexError):
            raise OdooError("This address is not an Odoo server.") from None

    # ------------------------------------------------------------ calls
    def call(self, model, method, ids=None, context=None, **named):
        """One method with named arguments."""
        if self.version is None:
            self.connect()
        if self.version >= 19:
            body = {**({"ids": ids} if ids is not None else {}), **({"context": context} if context else {}), **named}
            status, data = self._post(f"/json/2/{model}/{method}", body,
                                      {"Authorization": "bearer " + self.key, "X-Odoo-Database": self.database})
            if status >= 400:
                name = data.get("name", "") if isinstance(data, dict) else ""
                if status == 401:
                    raise OdooError("Odoo refused the API key. It may have expired: make a new one.")
                raise OdooError(readable(data.get("message") if isinstance(data, dict) else data) or name,
                                retry=status in (409, 503) or "Serialization" in name)
            return data
        options = {**named, **({"context": context} if context else {})}
        args = [ids] if ids is not None else []
        if method == "create":                       # Odoo 18 and before take the values of `create` only by position
            args = [options.pop("vals_list")]
        return self._rpc("object", "execute_kw", self.database, self.uid, self.key, model, method, args, options)

    def search_read(self, model, domain, fields, limit=80, context=None):
        return self.call(model, "search_read", domain=domain, fields=fields, limit=limit, context=context)

    def create(self, model, values):
        made = self.call(model, "create", vals_list=[values])
        return made[0] if isinstance(made, list) else made
