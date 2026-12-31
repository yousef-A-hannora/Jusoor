"""A requests session for addresses that come from websites, search results or clients: it only talks to the public internet.

The check is on the connection itself, before anything is sent. So it also covers redirects, and a name that gives another
address the second time it is looked up."""

import ipaddress

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import NewConnectionError


def is_public(address):
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


class _PublicOnly:
    def _new_conn(self):
        sock = super()._new_conn()
        address = sock.getpeername()[0]
        if not is_public(address):
            sock.close()
            raise NewConnectionError(self, f"{self.host} is not on the public internet")
        return sock


class _Http(_PublicOnly, HTTPConnection):
    pass


class _Https(_PublicOnly, HTTPSConnection):
    pass


class _HttpPool(HTTPConnectionPool):
    ConnectionCls = _Http


class _HttpsPool(HTTPSConnectionPool):
    ConnectionCls = _Https


class PublicAdapter(HTTPAdapter):
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {"http": _HttpPool, "https": _HttpsPool}


def session():
    out = requests.Session()
    out.mount("http://", PublicAdapter())
    out.mount("https://", PublicAdapter())
    return out
