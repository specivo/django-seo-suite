"""Verified search engine crawlers for hidden sitemaps (``SITEMAP_HIDDEN["verify_crawlers"]``).

A client passes when reverse DNS of its IP gives a host name under one of the
engine's documented suffixes and a forward lookup of that name returns the same
IP, the procedure Google and Bing document:

* Google (developers.google.com/search/docs/crawling-indexing/verifying-googlebot):
  ``googlebot.com`` only, the common crawlers (``crawl-*.googlebot.com``,
  ``geo-crawl-*.geo.googlebot.com``) that fetch sitemaps. The page also lists
  ``google.com`` and ``googleusercontent.com``; both are refused on purpose:
  ``google-proxy-*.google.com`` and ``*.gae.googleusercontent.com`` are
  user-triggered fetchers (Sheets ``IMPORTXML``, Apps Script) that anyone can
  point at a URL, and Google Cloud customers' machines have reverse DNS under
  ``googleusercontent.com``. Do not "fix" this to match Google's list.
* Bing (blogs.bing.com/webmaster, "How to verify that Bingbot is Bingbot";
  bing.com/webmasters/help/how-to-verify-bingbot-3905dc26): ``search.msn.com``.

Fail closed: an error, a timeout, a mismatch, an unusable client IP or all DNS
workers busy refuse the request. A request whose User-Agent does not name the
engine's crawler (``Googlebot``, ``bingbot``) is refused before any lookup, so
DNS work is spent only on clients that claim to be a crawler. Lookups run in a small thread pool with a
timeout (``socket`` has none for these calls), and the result is cached per IP
in ``CACHE_BACKEND``. No dependency beyond the standard library.

The client IP is ``REMOTE_ADDR`` unless ``client_ip_header`` names a header a
trusted proxy sets; then the ``trusted_proxies``-th value from the right of the
comma list is used, so a value the client put in front cannot be spoofed.

Internal: only the ``verify_crawlers``, ``client_ip_header`` and ``trusted_proxies``
settings are public.
"""

from __future__ import annotations

import hashlib
import ipaddress
import logging
import os
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from ..cache import _prefix, _safe_get, _safe_set

logger = logging.getLogger("seo_suite")

#: Host name suffixes per engine (see the module docstring for the sources).
ENGINE_SUFFIXES: dict[str, tuple[str, ...]] = {
    "google": ("googlebot.com",),
    "bing": ("search.msn.com",),
}
#: User-Agent tokens per engine; a request must claim one before a lookup is spent on it.
ENGINE_AGENTS: dict[str, str] = {"google": "googlebot", "bing": "bingbot"}
#: Seconds one DNS lookup (reverse plus forward) may take before the request is refused.
DNS_TIMEOUT = 2.0
#: Concurrent lookups; when all are busy, further requests are refused at once (no queue).
MAX_LOOKUPS = 4
VERIFIED_TTL = 6 * 3600
REFUSED_TTL = 10 * 60
#: Errors and timeouts are cached briefly, so a real crawler is not shut out for long.
ERROR_TTL = 60

_executor: ThreadPoolExecutor | None = None
_executor_lock = threading.Lock()
_slots = threading.BoundedSemaphore(MAX_LOOKUPS)


def client_ip(request, header: str | None = None, trusted_proxies: int = 1) -> str | None:
    """The client IP (normalised), or ``None`` when the source holds no valid address."""
    if header is None:
        raw = request.META.get("REMOTE_ADDR", "")
    else:
        values = [value.strip() for value in str(request.META.get(header, "")).split(",")]
        if len(values) < trusted_proxies:
            return None
        raw = values[-trusted_proxies]
    if "%" in raw:  # a scoped IPv6 address ("fe80::1%eth0") is never a crawler's
        return None
    try:
        address = ipaddress.ip_address(raw)
    except ValueError:
        return None
    # A dual-stack socket reports IPv4 clients as ::ffff:a.b.c.d; DNS answers in IPv4.
    mapped = getattr(address, "ipv4_mapped", None)
    return str(mapped or address)


def host_allowed(hostname: str, engines) -> bool:
    """Whether ``hostname`` is under a documented suffix of one of ``engines``."""
    host = hostname.lower().rstrip(".")
    for engine in engines:
        for suffix in ENGINE_SUFFIXES.get(engine, ()):
            if host.endswith("." + suffix):
                return True
    return False


def _lookup(ip: str, engines) -> bool:
    """Reverse DNS, suffix test, forward confirmation. Runs in a worker thread."""
    hostname = socket.gethostbyaddr(ip)[0]
    if not host_allowed(hostname, engines):
        return False
    wanted = ipaddress.ip_address(ip)
    for info in socket.getaddrinfo(hostname.rstrip("."), None, proto=socket.IPPROTO_TCP):
        try:
            if ipaddress.ip_address(str(info[4][0]).split("%")[0]) == wanted:
                return True
        except ValueError:
            continue
    return False


def _run(slots, ip: str, engines) -> bool:
    try:
        return _lookup(ip, engines)
    finally:
        slots.release()


def _pool() -> ThreadPoolExecutor:
    global _executor
    with _executor_lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(max_workers=MAX_LOOKUPS, thread_name_prefix="seo_suite_dns")
        return _executor


def _reset_after_fork() -> None:
    """A forked child inherits the pool's thread objects but not the threads: start afresh."""
    global _executor, _executor_lock, _slots
    _executor = None
    _executor_lock = threading.Lock()
    _slots = threading.BoundedSemaphore(MAX_LOOKUPS)


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_after_fork)


def _store(key: str, verified: bool) -> None:
    ttl = VERIFIED_TTL if verified else REFUSED_TTL
    _safe_set(key, "1" if verified else "0", ttl, "storing a crawler verification")


def _store_late(key: str, future) -> None:
    """A lookup that finished after the timeout: keep its answer for the crawler's next visit."""
    try:
        if not future.cancelled() and future.exception() is None:
            _store(key, bool(future.result()))
    except Exception:  # noqa: BLE001 - runs in the worker thread; nothing may escape
        logger.debug("seo_suite: could not store a late crawler verification", exc_info=True)


def _verify(ip: str, engines, key: str) -> bool | None:
    """``True``/``False``; ``None`` when no worker was free (not cached).

    A timeout or a resolver error refuses the request and caches the refusal for
    ``ERROR_TTL``; a lookup that completes later replaces it with its real answer.
    """
    slots = _slots
    if not slots.acquire(blocking=False):
        return None
    try:
        future = _pool().submit(_run, slots, ip, engines)
    except Exception:  # noqa: BLE001 - e.g. interpreter shutting down
        slots.release()
        return False
    try:
        verified = bool(future.result(timeout=DNS_TIMEOUT))
    except Exception:  # noqa: BLE001 - timeout, NXDOMAIN, resolver error: fail closed
        _safe_set(key, "0", ERROR_TTL, "storing a crawler verification")
        if not future.done():
            future.add_done_callback(lambda done: _store_late(key, done))
        return False
    _store(key, verified)
    return verified


def _key(ip: str, engines) -> str:
    digest = hashlib.sha256(f"{ip}\x00{','.join(engines)}".encode()).hexdigest()[:24]
    return f"{_prefix()}:sitemap-crawler:{digest}"


_BUSY_LOG_INTERVAL = 60.0
_next_busy_log = 0.0


def _log_busy() -> None:
    global _next_busy_log
    now = time.monotonic()
    if now >= _next_busy_log:
        _next_busy_log = now + _BUSY_LOG_INTERVAL
        logger.warning("seo_suite: hidden sitemap: every DNS worker is busy; requests are refused")


def is_verified_crawler(request, config) -> bool:
    """Whether ``request`` comes from a verified crawler of ``config.verify_crawlers``."""
    agent = request.META.get("HTTP_USER_AGENT", "").lower()
    engines = tuple(engine for engine in config.verify_crawlers if ENGINE_AGENTS.get(engine, "\0") in agent)
    ip = client_ip(request, config.client_ip_header, config.trusted_proxies)
    if ip is None or not engines:
        return False
    key = _key(ip, engines)
    cached = _safe_get(key, "reading a crawler verification")
    if cached in ("1", "0"):
        return cached == "1"
    verified = _verify(ip, engines, key)
    if verified is None:
        _log_busy()
        return False
    return verified
