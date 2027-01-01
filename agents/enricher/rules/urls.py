"""Offline URL interpretation. Never infer an origin for a relative provider result."""

from __future__ import annotations

import base64
import html
import ipaddress
import re
import socket
from dataclasses import dataclass, field
from functools import lru_cache
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit

import idna
from publicsuffix2 import PublicSuffixList


@lru_cache(maxsize=1)
def suffixes():
    return PublicSuffixList()


def registered(host: str) -> str:
    host = host.lower().strip(".")
    if not host or "." not in host:
        return ""
    suffix = suffixes().get_tld(host, strict=True)
    if not suffix:
        return ".".join(host.split(".")[-2:])
    return suffixes().get_sld(host) if host != suffix else ""


@dataclass
class URLRecord:
    raw_url: str
    original_source_provider: str = ""
    normalized_url: str = ""
    resolved_url: str = ""
    canonical_url: str = ""
    registered_domain: str = ""
    redirect_chain: list[str] = field(default_factory=list)
    resolution_status: str = "unresolved"


def public_ip(value: str) -> bool:
    ip = ipaddress.ip_address(value)
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_loopback or ip.is_link_local)


def public_addresses(host: str, port: int):
    answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not answers or not all(public_ip(row[4][0]) for row in answers):
        raise OSError("restricted DNS destination")
    return answers


def destination(host, path, pairs):
    q = dict(pairs)
    root = registered(host)
    if root == "facebook.com" and path in ("/l.php", "/flx/warn/"):
        return q.get("u", "")
    if root == "bing.com" and path == "/ck/a":
        data = q.get("u", "")
        if data.startswith("a1"):
            return base64.urlsafe_b64decode(data[2:] + "===").decode()
        return data
    if root == "duckduckgo.com" and path.startswith("/l/"):
        return q.get("uddg", "")
    if root in {"google.com", "google.com.eg", "google.ae", "google.com.sa"} and path == "/url":
        return q.get("url") or q.get("q", "")
    if root == "yahoo.com" and "/RU=" in path:
        return unquote(path.split("/RU=", 1)[1].split("/RK=", 1)[0])
    return None


def resolve(raw: str, base: str | None = None, provider: str = "") -> URLRecord:
    record = URLRecord(str(raw or ""), provider)
    value = html.unescape(record.raw_url).strip()
    try:
        if not value or len(value) > 8192 or value.startswith(("#", "///")):
            return record
        if base and not urlsplit(value).scheme:
            value = urljoin(base, value)
        for _ in range(6):
            if re.search(r"[\x00-\x1f\\]", value):
                return record
            for _ in range(2):
                if re.match(r"^https?%[23]", value, re.I):
                    value = unquote(value)
            u = urlsplit("https:" + value if value.startswith("//") else value)
            if u.username is not None or any(key.casefold() in {"access_token","token","api_key","apikey","password","signature","auth","key"} for key,_ in parse_qsl(u.query,max_num_fields=128)):
                record.raw_url="[sensitive URL withheld]"
                record.normalized_url=""
                record.redirect_chain.clear()
                return record
            if u.scheme not in {"http", "https"} or not u.hostname or u.username is not None:
                return record
            if u.port not in (None, 443 if u.scheme == "https" else 80):
                return record
            host = idna.encode(u.hostname.rstrip("."), uts46=True, std3_rules=True).decode()
            if not registered(host) or host.endswith((".internal", ".localhost", ".local", ".home.arpa")):
                return record
            if re.fullmatch(r"(?:0x[0-9a-f]+|\d+)(?:\.(?:0x[0-9a-f]+|\d+))*", host):
                return record
            pairs = parse_qsl(u.query, keep_blank_values=True, max_num_fields=128)
            filtered = [
                (k, v)
                for k, v in pairs
                if not k.lower().startswith("utm_") and k.lower() not in {"gclid", "fbclid", "msclkid"}
            ]
            url = urlunsplit(
                (u.scheme, host, u.path, urlencode(filtered) if pairs != filtered else u.query, "")
            )
            if url in record.redirect_chain:
                return record
            if not record.normalized_url:
                record.normalized_url = url
            record.redirect_chain.append(url)
            value = destination(host, u.path, pairs)
            if value is None:
                record.registered_domain = registered(host)
                record.resolved_url = record.canonical_url = url
                record.resolution_status = "resolved"
                break
    except (ValueError, UnicodeError, idna.IDNAError):
        pass
    return record
