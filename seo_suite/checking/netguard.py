"""One HTTP request to the internet that cannot reach the server's own network (SSRF guard).

Only ``seo_check --links --external`` sends such requests. Every request goes through
:meth:`Client.request`, which:

- accepts ``http`` and ``https`` only, on ports 80 and 443 only, and refuses URLs with
  credentials (``user:pass@``);
- uses ``http.client`` directly: no proxy (``HTTP_PROXY`` and the like are never read, so a
  proxy cannot reach an address the guard would refuse), no cookies, no authentication,
  no ``Referer``; the only headers sent are ``Host``, ``User-Agent``, ``Accept``,
  ``Accept-Encoding: identity`` and ``Connection: close``;
- resolves the host name once, at connect time, with ``getaddrinfo``, and refuses the host
  when **any** address it resolves to is not a public unicast address: loopback, private
  (RFC 1918, ``fc00::/7``), link-local (``169.254.0.0/16`` with the cloud metadata
  address, ``fe80::/10``), shared (``100.64.0.0/10``), multicast, reserved, unspecified, and
  the IPv4 address inside an IPv4-mapped, IPv4-compatible, 6to4, Teredo or NAT64 IPv6
  address. The socket connects to one of the vetted addresses, never to the name again,
  so DNS rebinding between the check and the connection is not possible. TLS still
  verifies the certificate against the host name;
- caps the time (a timeout per socket operation and an overall deadline) and the bytes
  read (headers by ``http.client``'s limits, the body by ``max_bytes``).

Redirects are never followed here: the caller follows them one hop at a time, and each
hop is a new guarded request, so every hop is checked again.

Tests reach a local server through the private ``_allow`` argument of :class:`AddressGuard`;
no setting turns the guard off.
"""

from __future__ import annotations

import contextlib
import http.client
import ipaddress
import logging
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

__all__ = ["ALLOWED_PORTS", "AddressGuard", "Answer", "Client", "Refused", "address_problem", "url_problem"]

ALLOWED_SCHEMES = ("http", "https")
ALLOWED_PORTS = frozenset({80, 443})
_NAT64 = (ipaddress.ip_network("64:ff9b::/96"),)
#: Refused whatever this Python's ``ipaddress`` says (its answers changed between patch releases):
#: SIIT ``::ffff:0:0:0/96``, local-use NAT64 ``64:ff9b:1::/48``, discard ``100::/64``, documentation.
_DENIED = tuple(
    ipaddress.ip_network(network)
    for network in ("::ffff:0:0:0/96", "64:ff9b:1::/48", "100::/64", "2001:db8::/32", "192.0.0.0/24")
)
#: Addresses of one name tried at most, so a name with many dead addresses cannot stall a worker.
MAX_ADDRESSES = 3
_TLS: list = []
logger = logging.getLogger("seo_suite")
_PATH_SAFE = "/%:@!$&'()*+,;=-._~"
_QUERY_SAFE = _PATH_SAFE + "?"


class Refused(Exception):
    """The request was not sent. ``reason`` is a short slug (``private_address``, ``scheme``, ...)."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class Answer:
    """What one request got: ``status`` and ``location`` (as sent), or ``error``; ``refused`` when not sent."""

    status: int | None = None
    location: str | None = None
    body: bytes = b""
    error: str | None = None
    refused: str | None = None
    timed_out: bool = False
    dns_failed: bool = False


# -- addresses ---------------------------------------------------------------------------------
def _embedded_v4(ip: ipaddress.IPv6Address) -> list[ipaddress.IPv4Address]:
    found = []
    if ip.ipv4_mapped is not None:
        found.append(ip.ipv4_mapped)
    if ip.sixtofour is not None:
        found.append(ip.sixtofour)
    if ip.teredo is not None:
        found.extend(ip.teredo)
    if any(ip in network for network in _NAT64) or int(ip) >> 32 == 0:  # NAT64, IPv4-compatible
        found.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    return found


def _not_public(ip) -> bool:
    return (
        not ip.is_global or ip.is_multicast or ip.is_private or ip.is_loopback or ip.is_link_local
        or ip.is_reserved or ip.is_unspecified
    )  # fmt: skip


def address_problem(address: str) -> str | None:
    """Why ``address`` (an IP literal) may not be contacted, or ``None`` for a public unicast address."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return f"{address!r} is not an IP address"
    candidates = [ip, *(_embedded_v4(ip) if ip.version == 6 else [])]
    if any(_not_public(candidate) for candidate in candidates) or any(
        ip.version == network.version and ip in network for network in _DENIED
    ):
        return "not a public address"
    return None


class AddressGuard:
    """Resolves a host once and vets every address. ``_allow`` and ``_resolver`` exist for tests only."""

    def __init__(self, *, _allow=(), _resolver=None):
        self._allow = tuple(ipaddress.ip_network(network) for network in _allow)
        self._resolver = _resolver or socket.getaddrinfo

    def _allowed(self, address: str) -> bool:
        try:
            ip = ipaddress.ip_address(address.split("%", 1)[0])
        except ValueError:
            return False
        return any(ip.version == network.version and ip in network for network in self._allow)

    def resolve(self, host: str, port: int) -> list[tuple]:
        """``(family, sockaddr)`` of every address of ``host``; :class:`Refused` if one is not public.

        An IP literal is vetted as it is, without a lookup.
        """
        try:
            literal = ipaddress.ip_address(host.strip("[]").split("%", 1)[0])
        except ValueError:
            literal = None
        if literal is not None and not self._allowed(str(literal)):
            if address_problem(str(literal)):
                raise Refused("private_address", "the host is not a public address")
        infos = self._resolver(host, port, 0, socket.SOCK_STREAM)
        addresses = []
        for family, _type, _proto, _name, sockaddr in infos:
            problem = None if self._allowed(sockaddr[0]) else address_problem(sockaddr[0])
            if problem:  # the address itself only in the debug log: reports may be shared
                logger.debug("seo_suite: link check refused %s: it resolves to %s", host, sockaddr[0])
                raise Refused("private_address", f"{host} resolves to a non-public address")
            addresses.append((family, sockaddr))
        if not addresses:
            raise socket.gaierror(socket.EAI_NONAME, f"{host} has no address")
        return addresses


# -- connections -------------------------------------------------------------------------------
def _tls_context() -> ssl.SSLContext:
    """One verifying TLS context for the process (loading the CA store once)."""
    if not _TLS:
        _TLS.append(ssl.create_default_context())
    return _TLS[0]


class _Vetted:
    """Mixin: the connection's socket comes from :meth:`AddressGuard.resolve`, never from the name."""

    def _setup_guard(self, guard: AddressGuard) -> None:
        self._guard = guard
        self._vetted = False
        self._create_connection = self._connect_vetted

    def _connect_vetted(self, address, timeout=None, source_address=None, **_kwargs):
        host, port = address
        last: OSError | None = None
        deadline = time.monotonic() + (timeout or 10.0)  # every address together within one timeout
        for family, sockaddr in self._guard.resolve(host, port)[:MAX_ADDRESSES]:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            sock = socket.socket(family, socket.SOCK_STREAM)
            try:
                sock.settimeout(remaining)
                sock.connect(sockaddr)
                sock.settimeout(timeout)
            except OSError as exc:
                sock.close()
                last = exc
                continue
            self._vetted = True
            return sock
        raise last or TimeoutError(f"could not connect to {host} in time")

    def connect(self):
        self._create_connection = self._connect_vetted  # http.client reads this attribute in connect()
        super().connect()
        if not self._vetted:  # a Python whose connect() no longer uses the hook: fail closed
            self.close()
            raise Refused("guard", "the connection could not be vetted")


class _HTTPConnection(_Vetted, http.client.HTTPConnection):
    def __init__(self, host, port, *, timeout, guard):
        super().__init__(host, port, timeout=timeout)
        self._setup_guard(guard)


class _HTTPSConnection(_Vetted, http.client.HTTPSConnection):
    def __init__(self, host, port, *, timeout, guard):
        super().__init__(host, port, timeout=timeout, context=_tls_context())
        self._setup_guard(guard)


# -- one request -------------------------------------------------------------------------------
def url_problem(url: str, ports=ALLOWED_PORTS) -> Refused | None:
    """Why ``url`` is never requested (scheme, port, credentials, host), or ``None``."""
    try:
        parts = urlsplit(url)
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return Refused("invalid", "the URL cannot be parsed")
    if parts.scheme not in ALLOWED_SCHEMES:
        return Refused("scheme", f"scheme {parts.scheme or '(none)'} is not http or https")
    if parts.username is not None or parts.password is not None:
        return Refused("credentials", "the URL holds credentials")
    if not parts.hostname:
        return Refused("invalid", "the URL has no host")
    if port not in ports:
        return Refused("port", f"port {port} is not 80 or 443")
    return None


def _target(parts) -> str:
    path = quote(parts.path or "/", safe=_PATH_SAFE)
    return f"{path}?{quote(parts.query, safe=_QUERY_SAFE)}" if parts.query else path


def _ascii_host(host: str) -> str:
    try:
        host.encode("ascii")
        return host
    except UnicodeEncodeError:
        return host.encode("idna").decode("ascii")


def _shutdown(connection) -> None:
    sock = getattr(connection, "sock", None)
    if sock is not None:
        with contextlib.suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)


@dataclass(frozen=True)
class Client:
    """How requests are sent: the guard, the ``User-Agent``, the timeout and the ports allowed."""

    guard: AddressGuard
    agent: str
    timeout: float = 10.0
    ports: frozenset = ALLOWED_PORTS

    def request(self, url: str, method: str, max_bytes: int = 0) -> Answer:
        """One ``method`` request of ``url`` through the guard (see the module docstring); never raises."""
        problem = url_problem(url, self.ports)
        if problem is not None:
            return Answer(error=str(problem), refused=problem.reason)
        parts = urlsplit(url)
        try:
            host = _ascii_host(parts.hostname)
        except UnicodeError:
            return Answer(error="the host name is not valid", refused="invalid")
        secure = parts.scheme == "https"
        cls = _HTTPSConnection if secure else _HTTPConnection
        connection = cls(host, parts.port or (443 if secure else 80), timeout=self.timeout, guard=self.guard)
        watchdog = threading.Timer(self.timeout * 3, _shutdown, (connection,))  # overall deadline
        watchdog.daemon = True
        watchdog.start()
        try:
            return self._send(connection, method, _target(parts), max_bytes)
        finally:
            watchdog.cancel()
            connection.close()

    def _send(self, connection, method: str, target: str, max_bytes: int) -> Answer:
        try:
            connection.putrequest(method, target, skip_accept_encoding=True)
            for name, value in (("User-Agent", self.agent), ("Accept", "*/*"), ("Accept-Encoding", "identity"),
                                ("Connection", "close")):  # fmt: skip
                connection.putheader(name, value)
            connection.endheaders()
            response = connection.getresponse()
            body = response.read(max_bytes) if method == "GET" and max_bytes else b""
            return Answer(response.status, response.getheader("Location"), body)
        except Refused as exc:
            return Answer(error=str(exc), refused=exc.reason)
        except socket.gaierror as exc:
            return Answer(error=f"DNS: {exc}"[:300], dns_failed=True)
        except TimeoutError as exc:
            return Answer(error=f"timeout: {exc}"[:300], timed_out=True)
        except Exception as exc:  # noqa: BLE001 - every network failure is an answer, never a crash
            return Answer(error=f"{type(exc).__name__}: {exc}"[:300])
