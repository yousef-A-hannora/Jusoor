"""Native 2-way Odoo CRM integration (stdlib xmlrpc.client, SSRF-safe, encrypted secrets)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import xmlrpc.client
from typing import Any
from urllib.parse import urlparse

from shared import tickets
from shared.tickets import OPT_OUT_FILTER

_MARKER_RE = re.compile(r"\[jusoor_lead:(\d+)\]")
_BOUNCE_WORDS = (
    "unreachable", "bounce", "bounced", "wrong number", "wrong_number",
    "invalid", "closed", "shut down", "disconnected", "no such",
)
_MEETING_WORDS = ("meeting", "demo", "qualified", "discovery", "call booked", "presentation")
_QUOTE_WORDS = ("proposal", "quote", "quotation", "offer", "rfq", "negotiation")
_VALID_OUTCOMES = frozenset({
    "contacted", "replied", "meeting", "quote", "deal", "not_interested",
    "bounced", "wrong_number", "closed_company",
})
_DEFAULT_TIMEOUT = 15.0


class OdooError(RuntimeError):
    """Raised when an Odoo configuration, security, or RPC error occurs."""


def _master_key() -> bytes:
    raw = os.environ.get("ODOO_SECRET_KEY") or os.environ.get("JUSOOR_SECRET_KEY") or "jusoor-dev-odoo-key-change-me"
    return hashlib.sha256(raw.encode("utf-8")).digest()


def _derived_keys() -> tuple[bytes, bytes]:
    master = _master_key()
    enc_key = hmac.new(master, b"enc", hashlib.sha256).digest()
    mac_key = hmac.new(master, b"mac", hashlib.sha256).digest()
    return enc_key, mac_key


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hashlib.sha256(key + nonce + counter.to_bytes(4, "big")).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def encrypt_secret(plaintext: str) -> str:
    """Encrypt a secret at rest using domain-separated HMAC-SHA256 authenticated stream cipher (stdlib only)."""
    enc_key, mac_key = _derived_keys()
    nonce = secrets.token_bytes(16)
    data = plaintext.encode("utf-8")
    stream = _keystream(enc_key, nonce, len(data))
    ct = bytes(a ^ b for a, b in zip(data, stream))
    tag = hmac.new(mac_key, b"v1:" + nonce + ct, hashlib.sha256).digest()
    return "v1:" + base64.urlsafe_b64encode(nonce + tag + ct).decode("ascii")


def decrypt_secret(token: str) -> str:
    """Decrypt and verify a secret produced by `encrypt_secret()`."""
    if not token or not token.startswith("v1:"):
        raise OdooError("Invalid encrypted secret format")
    try:
        blob = base64.urlsafe_b64decode(token[3:].encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise OdooError("Corrupted encrypted secret") from exc
    if len(blob) < 48:
        raise OdooError("Corrupted encrypted secret")
    nonce, tag, ct = blob[:16], blob[16:48], blob[48:]
    enc_key, mac_key = _derived_keys()
    expected = hmac.new(mac_key, b"v1:" + nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected):
        raise OdooError("Secret authentication failed")
    stream = _keystream(enc_key, nonce, len(ct))
    pt = bytes(a ^ b for a, b in zip(ct, stream))
    try:
        return pt.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise OdooError("Corrupted encrypted secret") from exc


def _is_public_ip(addr: str) -> bool:
    """Return True only for globally routable unicast IPs (handles IPv4-mapped IPv6 and zone IDs)."""
    cleaned = addr.split("%", 1)[0].strip()
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(
        ip.is_global
        and not (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        )
    )


def _assert_public_odoo_url(url: str) -> str:
    """Validate Odoo base URL against SSRF (https required unless ODOO_ALLOW_HTTP=1, global IPs only)."""
    cleaned = (url or "").strip().rstrip("/")
    parsed = urlparse(cleaned)
    allow_http = os.environ.get("ODOO_ALLOW_HTTP") == "1"
    if parsed.scheme not in (("https", "http") if allow_http else ("https",)):
        raise OdooError("Odoo URL must use https:// (set ODOO_ALLOW_HTTP=1 only for local dev)")
    if parsed.username or parsed.password:
        raise OdooError("Odoo URL must not embed credentials")
    host = parsed.hostname
    if not host:
        raise OdooError("Odoo URL is missing a valid hostname")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)

    bare_host = host.split("%", 1)[0].strip()
    try:
        ipaddress.ip_address(bare_host)
        is_literal = True
    except ValueError:
        is_literal = False

    if is_literal:
        if not _is_public_ip(host):
            raise OdooError(f"Blocked non-public Odoo IP address: {host}")
    else:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise OdooError(f"Could not resolve Odoo host '{host}'") from exc
        if not infos:
            raise OdooError(f"No IP addresses resolved for Odoo host '{host}'")
        for info in infos:
            ip_str = info[4][0]
            if not _is_public_ip(ip_str):
                raise OdooError(f"Blocked non-public Odoo host '{host}' -> {ip_str}")

    return cleaned


class _TimeoutTransport(xmlrpc.client.Transport):
    def __init__(self, timeout: float = _DEFAULT_TIMEOUT):
        super().__init__()
        self.timeout = timeout

    def make_connection(self, host):
        conn = super().make_connection(host)
        conn.timeout = self.timeout
        return conn


class _TimeoutSafeTransport(xmlrpc.client.SafeTransport):
    def __init__(self, timeout: float = _DEFAULT_TIMEOUT):
        super().__init__()
        self.timeout = timeout

    def make_connection(self, host):
        conn = super().make_connection(host)
        conn.timeout = self.timeout
        return conn


def _make_proxy(endpoint: str, timeout: float = _DEFAULT_TIMEOUT) -> xmlrpc.client.ServerProxy:
    transport = _TimeoutSafeTransport(timeout) if endpoint.startswith("https://") else _TimeoutTransport(timeout)
    return xmlrpc.client.ServerProxy(endpoint, transport=transport, allow_none=True)


def _format_lead_description(lead: dict[str, Any], company: dict[str, Any]) -> str:
    why = lead.get("reasons") or {}
    lines = [
        f"[jusoor_lead:{lead['lead_id']}]",
        f"Company: {company.get('company_name') or ''}",
        f"Country/City: {', '.join(x for x in (company.get('city'), company.get('country')) if x)}",
        f"Industry: {company.get('industry') or ''}",
        f"Need Score: {lead.get('need_score')}/100 (Band: {lead.get('band')})",
    ]
    if why.get("why_now"):
        lines.append(f"Why now: {why['why_now']}")
    if why.get("pitch_angle"):
        lines.append(f"Pitch angle: {why['pitch_angle']}")
    risks = why.get("risks") or []
    if risks:
        lines.append("Risks: " + "; ".join(str(r) for r in risks[:4]))
    urls = [str(r.get("source_url")) for r in (why.get("reasons") or []) if r.get("source_url")]
    if urls:
        lines.append("Proof URLs:\n" + "\n".join(f"- {u}" for u in urls[:5]))
    return "\n".join(lines)


class OdooClient:
    """Thin XML-RPC client for Odoo `crm.lead`."""

    def __init__(
        self,
        odoo_url: str,
        odoo_db: str,
        username: str,
        api_key: str,
        *,
        timeout: float = _DEFAULT_TIMEOUT,
        validate_url: bool = True,
    ):
        self.odoo_url = _assert_public_odoo_url(odoo_url) if validate_url else odoo_url.rstrip("/")
        self.odoo_db = odoo_db
        self.username = username
        self.api_key = api_key
        self.timeout = timeout
        self._uid: int | None = None

    def authenticate(self) -> int:
        if self._uid is not None:
            return self._uid
        try:
            common = _make_proxy(f"{self.odoo_url}/xmlrpc/2/common", timeout=self.timeout)
            uid = common.authenticate(self.odoo_db, self.username, self.api_key, {})
        except (xmlrpc.client.Error, OSError) as exc:
            raise OdooError(f"Odoo RPC failed: {type(exc).__name__}") from exc
        if isinstance(uid, bool) or not isinstance(uid, int) or uid <= 0:
            raise OdooError("Odoo authentication failed")
        self._uid = uid
        return uid

    def _models(self):
        return _make_proxy(f"{self.odoo_url}/xmlrpc/2/object", timeout=self.timeout)

    def _execute(self, model: str, method: str, args: list[Any], kwargs: dict[str, Any] | None = None):
        uid = self.authenticate()
        try:
            return self._models().execute_kw(
                self.odoo_db, uid, self.api_key, model, method, args, kwargs or {}
            )
        except (xmlrpc.client.Error, OSError) as exc:
            raise OdooError(f"Odoo RPC failed: {type(exc).__name__}") from exc

    def push_lead(
        self,
        lead: dict[str, Any],
        *,
        company: dict[str, Any],
        ticket_id: str,
        existing_odoo_id: int | None = None,
        default_stage_id: int | None = None,
    ) -> tuple[int, str]:
        """Create or update an Odoo `crm.lead` idempotently. Returns (odoo_lead_id, action)."""
        marker = f"[jusoor_lead:{lead['lead_id']}]"
        vals: dict[str, Any] = {
            "name": f"{company.get('company_name') or 'Lead'} — Jusoor ({lead.get('need_score')}/100)",
            "partner_name": company.get("company_name") or "",
            "phone": company.get("phone") or False,
            "email_from": company.get("email") or False,
            "website": company.get("website") or False,
            "description": _format_lead_description(lead, company),
            "referred": f"Jusoor:{ticket_id}",
        }

        target_id = existing_odoo_id
        if target_id is None:
            found = self._execute(
                "crm.lead",
                "search",
                [[["description", "ilike", marker]]],
                {"limit": 1},
            )
            if found:
                target_id = int(found[0])

        if target_id is not None:
            self._execute("crm.lead", "write", [[int(target_id)], vals])
            return int(target_id), "updated"

        if default_stage_id is not None:
            vals["stage_id"] = int(default_stage_id)
        created = self._execute("crm.lead", "create", [vals])
        return int(created), "created"

    def fetch_lead_states(self, odoo_lead_ids: list[int]) -> list[dict[str, Any]]:
        if not odoo_lead_ids:
            return []
        return self._execute(
            "crm.lead",
            "read",
            [[int(i) for i in odoo_lead_ids]],
            {"fields": ["id", "active", "probability", "stage_id", "lost_reason_id", "description"]},
        )


def _stage_name(rec: dict[str, Any]) -> str:
    stage = rec.get("stage_id")
    if isinstance(stage, (list, tuple)) and len(stage) >= 2:
        return str(stage[1] or "")
    return str(stage or "")


def _lost_reason_name(rec: dict[str, Any]) -> str:
    reason = rec.get("lost_reason_id")
    if isinstance(reason, (list, tuple)) and len(reason) >= 2:
        return str(reason[1] or "")
    return str(reason or rec.get("lost_reason") or "")


def map_odoo_state_to_outcome(rec: dict[str, Any]) -> str | None:
    """Map an Odoo `crm.lead` record dict to a Jusoor feedback outcome (or None)."""
    stage = _stage_name(rec).lower()
    prob = float(rec.get("probability") or 0)
    active = rec.get("active", True)

    if prob >= 100 or "won" in stage:
        return "deal"
    if active is False:
        reason = _lost_reason_name(rec).lower()
        if any(w in reason for w in _BOUNCE_WORDS):
            return "bounced"
        return "not_interested"
    if any(w in stage for w in _QUOTE_WORDS):
        return "quote"
    if any(w in stage for w in _MEETING_WORDS):
        return "meeting"
    return None


def get_connection(conn, user_id, *, include_secrets: bool = False) -> dict[str, Any] | None:
    row = conn.execute(
        """SELECT user_id, odoo_url, odoo_db, username, api_key_enc, default_stage_id,
                  auto_push, webhook_secret, last_sync_at, created_at, updated_at
           FROM app.odoo_connections WHERE user_id = %s""",
        (user_id,),
    ).fetchone()
    if row is None:
        return None
    if include_secrets:
        return dict(row)
    return {
        "user_id": row["user_id"],
        "odoo_url": row["odoo_url"],
        "odoo_db": row["odoo_db"],
        "username": row["username"],
        "default_stage_id": row["default_stage_id"],
        "auto_push": bool(row["auto_push"]),
        "has_api_key": bool(row["api_key_enc"]),
        "has_webhook_secret": bool(row["webhook_secret"]),
        "last_sync_at": row["last_sync_at"],
    }


def save_connection(
    conn,
    user_id,
    *,
    odoo_url: str,
    odoo_db: str,
    username: str,
    api_key: str = "",
    default_stage_id: int | None = None,
    auto_push: bool = False,
    webhook_secret: str | None = None,
) -> dict[str, Any]:
    safe_url = _assert_public_odoo_url(odoo_url)
    raw_key = (api_key or "").strip()
    if raw_key:
        enc_key = encrypt_secret(raw_key)
    else:
        existing = get_connection(conn, user_id, include_secrets=True)
        if existing and existing.get("api_key_enc"):
            enc_key = existing["api_key_enc"]
        else:
            raise OdooError("API key is required")
    enc_wh = encrypt_secret(webhook_secret.strip()) if (webhook_secret and webhook_secret.strip()) else None
    with conn.transaction():
        conn.execute(
            """INSERT INTO app.odoo_connections
                   (user_id, odoo_url, odoo_db, username, api_key_enc, default_stage_id, auto_push, webhook_secret, updated_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now())
               ON CONFLICT (user_id) DO UPDATE SET
                   odoo_url = EXCLUDED.odoo_url,
                   odoo_db = EXCLUDED.odoo_db,
                   username = EXCLUDED.username,
                   api_key_enc = EXCLUDED.api_key_enc,
                   default_stage_id = EXCLUDED.default_stage_id,
                   auto_push = EXCLUDED.auto_push,
                   webhook_secret = COALESCE(EXCLUDED.webhook_secret, app.odoo_connections.webhook_secret),
                   updated_at = now()""",
            (user_id, safe_url, odoo_db.strip(), username.strip(), enc_key, default_stage_id, bool(auto_push), enc_wh),
        )
    return get_connection(conn, user_id, include_secrets=False)


def delete_connection(conn, user_id) -> bool:
    """Remove the user's saved Odoo connection."""
    with conn.transaction():
        res = conn.execute("DELETE FROM app.odoo_connections WHERE user_id = %s", (user_id,))
    return bool(res.rowcount)


def test_connection(conn, user_id, *, client: OdooClient | None = None) -> dict[str, Any]:
    """Authenticate against the user's saved Odoo server and return uid."""
    cfg = get_connection(conn, user_id, include_secrets=True)
    if cfg is None and client is None:
        raise OdooError("Odoo connection is not configured")
    odoo = client or _client_from_row(cfg)
    uid = odoo.authenticate()
    return {"ok": True, "uid": uid}


def _client_from_row(cfg: dict[str, Any]) -> OdooClient:
    api_key = decrypt_secret(cfg["api_key_enc"])
    return OdooClient(cfg["odoo_url"], cfg["odoo_db"], cfg["username"], api_key)


def push_ticket_leads(
    conn,
    user_id,
    ticket_id,
    *,
    lead_ids: list[int] | None = None,
    client: OdooClient | None = None,
) -> dict[str, Any]:
    """Push scored non-opted-out leads from a user's ticket to Odoo idempotently.

    External RPC calls run outside DB transactions; each link row commits independently.
    """
    cfg = get_connection(conn, user_id, include_secrets=True)
    if cfg is None and client is None:
        raise OdooError("Odoo connection is not configured")
    odoo = client or _client_from_row(cfg)
    default_stage_id = cfg["default_stage_id"] if cfg else None

    params: list[Any] = [ticket_id, user_id]
    filter_sql = ""
    if lead_ids:
        filter_sql = " AND l.lead_id = ANY(%s) "
        params.append([int(i) for i in lead_ids])

    rows = conn.execute(
        """SELECT l.lead_id, l.company_id, l.need_score, l.band, l.reasons,
                  c.company_name, c.country, c.city, c.industry, c.phone, c.email, c.website,
                  lk.odoo_lead_id
           FROM app.ticket_leads l
           JOIN app.tickets t USING (ticket_id)
           JOIN core.companies c USING (company_id)
           LEFT JOIN app.odoo_lead_links lk ON lk.user_id = t.user_id AND lk.lead_id = l.lead_id
           WHERE l.ticket_id = %s AND t.user_id = %s AND l.state = 'scored'
             """ + OPT_OUT_FILTER + filter_sql + """
           ORDER BY l.need_score DESC, l.rank""",
        tuple(params),
    ).fetchall()

    created = updated = 0
    pushed: list[dict[str, Any]] = []
    for row in rows:
        odoo_id, action = odoo.push_lead(
            row,
            company=row,
            ticket_id=str(ticket_id),
            existing_odoo_id=row.get("odoo_lead_id"),
            default_stage_id=default_stage_id,
        )
        with conn.transaction():
            conn.execute(
                """INSERT INTO app.odoo_lead_links (user_id, ticket_id, lead_id, company_id, odoo_lead_id, synced_at)
                   VALUES (%s, %s, %s, %s, %s, now())
                   ON CONFLICT (user_id, lead_id) DO UPDATE SET
                       odoo_lead_id = EXCLUDED.odoo_lead_id,
                       synced_at = now()""",
                (user_id, ticket_id, row["lead_id"], row["company_id"], odoo_id),
            )
        if action == "created":
            created += 1
        else:
            updated += 1
        pushed.append({"lead_id": row["lead_id"], "odoo_lead_id": odoo_id, "action": action})
    return {"created": created, "updated": updated, "total": len(pushed), "leads": pushed}


def sync_odoo_outcomes(conn, user_id, *, client: OdooClient | None = None) -> dict[str, Any]:
    """Pull Odoo `crm.lead` state changes back into Jusoor feedback (and bounce-to-demote loop)."""
    cfg = get_connection(conn, user_id, include_secrets=True)
    if cfg is None and client is None:
        raise OdooError("Odoo connection is not configured")
    odoo = client or _client_from_row(cfg)

    links = conn.execute(
        """SELECT lead_id, odoo_lead_id, last_stage, last_outcome
           FROM app.odoo_lead_links WHERE user_id = %s""",
        (user_id,),
    ).fetchall()
    if not links:
        return {"checked": 0, "updated": 0}

    by_odoo_id = {int(lk["odoo_lead_id"]): lk for lk in links}
    states = odoo.fetch_lead_states(list(by_odoo_id.keys()))
    updated = 0
    for rec in states:
        oid = int(rec["id"])
        link = by_odoo_id.get(oid)
        if not link:
            continue
        stage = _stage_name(rec)
        outcome = map_odoo_state_to_outcome(rec)
        if outcome and outcome != link.get("last_outcome"):
            tickets.feedback(conn, int(link["lead_id"]), user_id, outcome, note=f"odoo_sync:{stage or 'lost'}")
            updated += 1
        with conn.transaction():
            conn.execute(
                """UPDATE app.odoo_lead_links
                   SET last_stage = %s, last_outcome = COALESCE(%s, last_outcome), synced_at = now()
                   WHERE user_id = %s AND lead_id = %s""",
                (stage, outcome, user_id, link["lead_id"]),
            )
    with conn.transaction():
        conn.execute(
            "UPDATE app.odoo_connections SET last_sync_at = now(), updated_at = now() WHERE user_id = %s",
            (user_id,),
        )
    return {"checked": len(states), "updated": updated}


def handle_odoo_webhook(conn, user_id, raw_body: bytes, signature: str | None) -> dict[str, Any]:
    """Verify HMAC-SHA256 signature and apply an Odoo webhook outcome to the user's linked lead."""
    cfg = get_connection(conn, user_id, include_secrets=True)
    if cfg is None or not cfg.get("webhook_secret"):
        raise PermissionError("Webhook secret not configured")
    if not signature:
        raise PermissionError("Missing webhook signature")

    raw_secret = cfg["webhook_secret"]
    secret = decrypt_secret(raw_secret) if str(raw_secret).startswith("v1:") else str(raw_secret)

    sig = signature.strip()
    if sig.startswith("sha256="):
        sig = sig[7:]
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig.lower(), expected.lower()):
        raise PermissionError("Invalid webhook signature")

    try:
        payload = json.loads(raw_body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid JSON payload") from exc
    if not isinstance(payload, dict):
        raise ValueError("JSON object required")

    raw_outcome = payload.get("outcome")
    if raw_outcome is not None:
        outcome = str(raw_outcome)
        if outcome not in _VALID_OUTCOMES:
            raise ValueError("Invalid outcome")
    else:
        outcome = map_odoo_state_to_outcome(payload)

    raw_id = payload.get("odoo_lead_id") if "odoo_lead_id" in payload else payload.get("id")
    if raw_id is None:
        return {"status": "ignored", "updated": False}
    if isinstance(raw_id, bool):
        raise ValueError("Invalid odoo_lead_id")
    try:
        oid = int(raw_id)
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid odoo_lead_id") from exc
    if not outcome:
        return {"status": "ignored", "updated": False}

    link = conn.execute(
        "SELECT lead_id FROM app.odoo_lead_links WHERE user_id = %s AND odoo_lead_id = %s LIMIT 1",
        (user_id, oid),
    ).fetchone()
    if link is None:
        return {"status": "unlinked", "updated": False}

    saved = tickets.feedback(conn, int(link["lead_id"]), user_id, outcome, note="odoo_webhook")
    if saved:
        with conn.transaction():
            conn.execute(
                """UPDATE app.odoo_lead_links
                   SET last_outcome = %s, last_stage = COALESCE(%s, last_stage), synced_at = now()
                   WHERE user_id = %s AND lead_id = %s""",
                (outcome, _stage_name(payload) or None, user_id, link["lead_id"]),
            )
    return {"status": "recorded", "lead_id": int(link["lead_id"]), "outcome": outcome, "updated": bool(saved)}
