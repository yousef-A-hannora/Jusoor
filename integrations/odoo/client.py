"""Calls to a client's Odoo with its API key. No module is installed in Odoo.

Odoo 19 and later: the JSON-2 API (/json/2/<model>/<method>). Odoo 14 to 18: JSON-RPC (/jsonrpc), the same calls as XML-RPC.
The address comes from the client, so it must be https on the public internet: a server that calls any address it is given
can be used to reach our own network. JUSOOR_ODOO_LOCAL=1 allows http and local addresses, for tests and own servers."""

import os
import re
from urllib.parse import urlsplit

from shared.url_safety import UnsafeURL, fetch as safe_fetch, validate_url

TIMEOUT = 30


class OdooError(Exception):
    """Something the client can act on: a wrong address, key or right. `retry`: it may work later."""

    def __init__(self, message, retry=False):
        super().__init__(message)
        self.retry = retry


class NeedMore(Exception):
    """The address and the key are not enough for this Odoo: `field` is what to ask the client for."""

    def __init__(self, field, message):
        super().__init__(message)
        self.field = field


def local_allowed():
    # Odoo addresses originate in user input. Never grant these requests an
    # internal-network exception; internal services use separate config paths.
    return False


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
    if parts.scheme != "https":
        raise OdooError("The address must start with https://, because your API key is sent to it.")
    try:
        normalized, _, _, _ = validate_url(text)
    except UnsafeURL as error:
        raise OdooError("This address cannot be reached from the internet: " + str(error)) from None
    parts = urlsplit(normalized)
    host = f"[{parts.hostname}]" if ":" in (parts.hostname or "") else parts.hostname
    return f"{parts.scheme}://{host}" + (f":{parts.port}" if parts.port else "")


def check_host(url):
    try:
        validate_url(url)
    except UnsafeURL as error:
        raise OdooError("This address cannot be reached from the internet: " + str(error)) from None


def readable(text):
    """The last line of an Odoo error, without its traceback."""
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    return re.sub(r"^[\w.]+(Error|Exception|Denied): ?", "", lines[-1])[:300] if lines else "unknown error"


class Odoo:
    """database and login may be empty: connect() finds them where Odoo allows it."""

    def __init__(self, url, key, database="", login=""):
        self.url, self.key, self.database, self.login = clean_url(url), key.strip(), database.strip(), login.strip()
        self.version = None
        self.uid = None

    # ------------------------------------------------------------ transport
    def _post(self, path, body, headers=None):
        check_host(self.url)
        try:
            import json
            answer = safe_fetch(
                self.url + path, method="POST", body=json.dumps(body).encode("utf-8"),
                headers={"User-Agent": "Jusoor", "Content-Type": "application/json", **(headers or {})},
                timeout=TIMEOUT, max_bytes=1_000_000,
                expected_content_types=("application/json",), max_redirects=0,
            )
        except UnsafeURL as error:
            raise OdooError("Odoo redirects or resolves to an unsafe address: " + str(error)) from None
        except Exception as error:
            raise OdooError("Odoo does not answer: " + type(error).__name__, retry=True) from None
        if answer.status == 429 or answer.status >= 500:
            raise OdooError(f"Odoo is busy or down (status {answer.status}).", retry=True)
        try:
            return answer.status, answer.json()
        except ValueError:
            raise OdooError(f"This address is not an Odoo server, or its API is closed (status {answer.status}).") from None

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
        """Finds the version, checks the key and fills in the database and the login. Returns the version's main number."""
        info = self._rpc_version()
        self.version = int(re.match(r"\D*(\d+)", str(info)).group(1))
        if self.version >= 19:
            self._connect_with_key()
        else:
            self._connect_with_login()
        return self.version

    def _connect_with_key(self):
        """Odoo 19 and later knows the user by the key, and the database by the address when the server has only one."""
        given = self.database
        for name in [given] if given else ["", *self._databases()]:
            self.database = name
            try:
                context = self.call("res.users", "context_get")
            except OdooError as error:
                if "status 404" in str(error):               # no such database, or the server has several
                    continue
                raise
            if not isinstance(context, dict) or not context.get("uid"):
                raise OdooError("Odoo refused the API key.")
            user = self.search_read("res.users", [["id", "=", context["uid"]]], ["login"], 1)
            self.login = user[0]["login"] if user else self.login
            return
        self.database = given
        if given:
            raise OdooError("This Odoo has no database with this name.")
        raise NeedMore("database", "This server has more than one database. Write the name of yours: it is on Odoo's login page.")

    def _connect_with_login(self):
        """Odoo 18 and before: the key works only together with the user's login and the database."""
        if not self.login:
            raise NeedMore("login", f"Your Odoo is version {self.version}. It also needs the email you log in with.")
        given = self.database
        for name in [given] if given else self._databases():
            try:
                self.uid = self._rpc("common", "authenticate", name, self.login, self.key, {})
            except OdooError as error:
                if "no database" in str(error) and not given:
                    continue
                raise
            if not self.uid:
                raise OdooError("Odoo refused the login. Check the email and the API key.")
            self.database = name
            return
        raise NeedMore("database", "We could not find the name of your database. It is on Odoo's login page, or ask who manages your Odoo.")

    def _databases(self):
        """Names to try: the server's only database, else the first part of the address (my-company.odoo.com)."""
        names = []
        try:
            _, data = self._post("/web/database/list", {"jsonrpc": "2.0", "method": "call", "params": {}})
            listed = data.get("result") if isinstance(data, dict) else None
            names = listed if isinstance(listed, list) and len(listed) == 1 else []
        except OdooError as error:
            if error.retry:
                raise
        host = urlsplit(self.url).hostname
        guess = host.split(".")[0] if re.search(r"[a-z]", host) and "." in host else ""
        return list(dict.fromkeys(name for name in [*names, guess] if isinstance(name, str) and name))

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
                                      {"Authorization": "bearer " + self.key,
                                       **({"X-Odoo-Database": self.database} if self.database else {})})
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
