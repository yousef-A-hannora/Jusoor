"""Pin connections to validated DNS answers, retaining hostname verification and SNI."""

import socket
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import BoundedSemaphore, local

import requests
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import NewConnectionError

from agents.enricher.rules.urls import public_addresses, resolve

_resolver = ThreadPoolExecutor(max_workers=4, thread_name_prefix="public_dns")
_slots = BoundedSemaphore(8)
metrics = local()


def bounded_lookup(host, port):
    if not _slots.acquire(blocking=False):
        raise OSError("resolver busy")
    start = time.monotonic()
    pending = _resolver.submit(public_addresses, host, port)
    pending.add_done_callback(lambda _: _slots.release())
    try:
        return pending.result(timeout=4)
    except TimeoutError as exc:
        pending.cancel()
        raise OSError("resolver deadline") from exc
    finally:
        metrics.dns_ms = getattr(metrics, "dns_ms", 0) + 1000 * (time.monotonic() - start)


class PublicConnection:
    def _new_conn(self):
        try:
            addresses = bounded_lookup(self.host, self.port)
            end = time.monotonic() + float(self.timeout)
            for family, kind, proto, _, address in addresses[:4]:
                sock = socket.socket(family, kind, proto)
                try:
                    sock.settimeout(max(0.01, end - time.monotonic()))
                    sock.connect(address)
                    return sock
                except OSError:
                    sock.close()
                    if time.monotonic() >= end:
                        break
        except OSError as exc:
            raise NewConnectionError(self, "DNS failed or restricted") from exc
        raise NewConnectionError(self, "connection failed")


class PublicHTTP(HTTPConnectionPool):
    class ConnectionCls(PublicConnection, HTTPConnection):
        pass


class PublicHTTPS(HTTPSConnectionPool):
    class ConnectionCls(PublicConnection, HTTPSConnection):
        pass


class PublicAdapter(requests.adapters.HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {"http": PublicHTTP, "https": PublicHTTPS}

    def send(self, request, **kwargs):
        if kwargs.get("proxies") or not resolve(request.url).canonical_url:
            raise requests.RequestException("restricted destination")
        metrics.attempts = getattr(metrics, "attempts", 0) + 1
        start = time.monotonic()
        try:
            return super().send(request, **kwargs)
        finally:
            metrics.headers_ms = getattr(metrics, "headers_ms", 0) + 1000 * (time.monotonic() - start)


def public_session():
    client = requests.Session()
    client.trust_env = False
    for scheme in ("http://", "https://"):
        client.mount(scheme, PublicAdapter())
    return client
