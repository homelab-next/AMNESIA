"""Request checks shared by the two local HTTP servers, made before anything else of a request.

Neither server has a login, so a request is only served when its ``Host`` names this machine or a name the owner
listed, and a request that changes something must be JSON and must not come from another site's page. Another
site's page may not read anything but the page's own files, and no answer may be shown in a frame.
"""
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler
from typing import Iterable
from urllib.parse import urlsplit

LOCAL_NAMES = frozenset({"127.0.0.1", "localhost", "::1"})
_PORTS = {"http": 80, "https": 443}


def _split(value: str) -> tuple[str, int | None] | None:
    """(name, port) of ``name``, ``name:port`` or ``[v6]:port``; None when it is none of these."""
    value = value.strip()
    if value.count(":") > 1 and not value.startswith("["):
        value = f"[{value}]"                       # a bare IPv6 address, as an owner may list it
    try:
        parts = urlsplit("//" + value)
        port = parts.port
    except ValueError:
        return None
    if parts.netloc != value or "@" in value or not parts.hostname:
        return None
    return parts.hostname, port


class GuardedHandler(BaseHTTPRequestHandler):
    allowed_hosts: frozenset[str] = frozenset()    # names the owner listed (--allow-host)

    bound_hosts: frozenset[str] = frozenset()      # the name the server was told to bind to
    hostless_paths: tuple[str, ...] = ()           # health checks that may be read without a Host header

    def is_page(self) -> bool:
        """Whether a GET of this path is the page itself, which a link from another site may open."""
        return False

    def end_headers(self) -> None:
        # here, so that every answer has them, refusals and errors included
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        super().end_headers()

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        refusal = self._refusal()
        if refusal is None:
            return True
        code, message = refusal
        body = json.dumps({"error": message}).encode()
        self.close_connection = True
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        return False

    def _refusal(self) -> tuple[int, str] | None:
        hosts = self.headers.get_all("Host") or []
        host = _split(hosts[0]) if len(hosts) == 1 else None
        arrived_on = self.connection.getsockname()[0]
        reads = self.command in ("GET", "HEAD")
        names = LOCAL_NAMES | self.allowed_hosts | self.bound_hosts | {arrived_on}
        health_check = reads and not hosts and self.path in self.hostless_paths
        if not health_check and (host is None or host[0] not in names):
            return 421, "This server does not answer to that Host name; list the name with --allow-host."
        site = self.headers.get("Sec-Fetch-Site")
        if reads:
            if site in ("cross-site", "same-site") and not self.is_page():
                return 403, "A page of another site may not read this."
            return None
        if self.headers.get_content_type() != "application/json":
            return 415, "Send this request with Content-Type: application/json."
        origins = self.headers.get_all("Origin") or []
        if origins and not (len(origins) == 1 and self._own_origin(origins[0], host)):
            return 403, "That Origin may not change anything here; list its name with --allow-host."
        if site == "cross-site" or (site == "same-site" and not (origins and _split_origin(origins[0])[0] == host[0])):
            return 403, "A page of another site may not change anything here."
        return None

    def _own_origin(self, origin: str, host: tuple[str, int | None]) -> bool:
        found = _split_origin(origin)
        if found is None:
            return False
        name, port, default = found
        if name in self.allowed_hosts:
            return True
        # not any local name: another program's page on this machine is a different origin
        return name == host[0] and port == (host[1] or default)


def _split_origin(origin: str) -> tuple[str, int, int] | None:
    """(name, port, the scheme's default port) of an Origin header; None for ``null`` and anything odd."""
    scheme, sep, rest = origin.partition("://")
    default = _PORTS.get(scheme.lower())
    found = _split(rest) if sep and default else None
    if found is None:
        return None
    return found[0], found[1] or default, default


def bound_names(host: str) -> frozenset[str]:
    """The bind address as a Host name; an address that means "every interface" is not one."""
    found = _split(host)
    return frozenset() if found is None or found[0] in ("0.0.0.0", "::") else frozenset({found[0]})


def host_names(values: Iterable[str]) -> frozenset[str]:
    """The names of the owner's ``--allow-host`` values; a value that is not a name is an error."""
    names = set()
    for value in values:
        found = _split(value)
        if found is None:
            raise ValueError(f"--allow-host {value!r} is not a host name")
        names.add(found[0])
    return frozenset(names)
