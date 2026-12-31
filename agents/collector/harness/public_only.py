"""urllib for addresses found on the web: it only talks to the public internet (checked on the connection, so redirects too).

Scrapling's own server does the same for the pages; this is for what we read without it (robots.txt)."""

import http.client
import ipaddress
import urllib.request


def is_public(address):
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def _check(connection):
    if not is_public(connection.sock.getpeername()[0]):
        connection.close()
        raise OSError(connection.host + " is not on the public internet")


class _Http(http.client.HTTPConnection):
    def connect(self):
        super().connect()
        _check(self)


class _Https(http.client.HTTPSConnection):
    def connect(self):
        super().connect()
        _check(self)


class _HttpHandler(urllib.request.HTTPHandler):
    def http_open(self, request):
        return self.do_open(_Http, request)


class _HttpsHandler(urllib.request.HTTPSHandler):
    def https_open(self, request):
        return self.do_open(_Https, request)


opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _HttpHandler, _HttpsHandler)
