"""The one place the package talks to an IndexNow endpoint: :func:`post_urls`.

* Standard library only (``urllib``); one ``POST`` of JSON per call, at most
  :data:`MAX_URLS_PER_REQUEST` URLs, all on one host.
* The endpoint comes from :data:`~seo_suite.indexnow.config.ENDPOINTS` by name;
  it is never built from a request, a row or an argument (no SSRF).
* Redirects are not followed, the body read is capped, the timeout is the
  ``TIMEOUT`` setting. Any failure becomes a :class:`SubmitResult`; nothing raises.
* The key travels in the JSON body only, never in a URL, and no log line here
  carries it, the URLs or the response body.

Tests replace :data:`OPENER` (or pass ``opener=``) with a fake: no socket is opened.
"""

from __future__ import annotations

import email.utils
import json
import logging
import math
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import timezone
from urllib.parse import urlsplit

from django.views.decorators.debug import sensitive_variables

from .config import ENDPOINTS, IndexNowConfig, indexnow_config

logger = logging.getLogger("seo_suite")

#: The protocol's limit of URLs in one POST (indexnow.org documentation).
MAX_URLS_PER_REQUEST = 10_000

#: Bytes of a response body read (and discarded); the status code is the answer.
MAX_RESPONSE_BYTES = 64 * 1024

#: The longest wait taken from a ``Retry-After`` header.
MAX_RETRY_AFTER = 24 * 3600


@dataclass(frozen=True)
class SubmitResult:
    """The answer to one POST. ``status`` is ``None`` when no HTTP answer came (timeout, network)."""

    status: int | None
    retry_after: float | None = None
    error: str = ""
    urls: int = 0
    elapsed: float = 0.0

    @property
    def ok(self) -> bool:
        """200 (received) or 202 (received, key check pending). Neither means "indexed"."""
        return self.status in (200, 202)

    @property
    def key_rejected(self) -> bool:
        return self.status == 403

    @property
    def rejected(self) -> bool:
        """400 or 422: the request will fail again unchanged; the URLs are dropped."""
        return self.status in (400, 422)

    @property
    def retry(self) -> bool:
        """Worth retrying later: no answer, a redirect, 429, 5xx or another status."""
        return not (self.ok or self.key_rejected or self.rejected)


def _build_opener() -> urllib.request.OpenerDirector:
    """HTTPS only, no redirect handler (a 3xx becomes an error), proxies from the environment."""
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.ProxyHandler(),
        urllib.request.UnknownHandler(),
        urllib.request.HTTPSHandler(context=ssl.create_default_context()),
        urllib.request.HTTPDefaultErrorHandler(),
        urllib.request.HTTPErrorProcessor(),
    ):
        opener.add_handler(handler)
    return opener


#: The opener every request goes through; ``None`` until first use. Tests replace it.
OPENER: urllib.request.OpenerDirector | None = None


def _opener() -> urllib.request.OpenerDirector:
    global OPENER
    if OPENER is None:
        OPENER = _build_opener()
    return OPENER


def user_agent() -> str:
    from .. import __version__

    return f"django-seo-suite/{__version__}"


def parse_retry_after(value: str | None, *, now: float | None = None) -> float | None:
    """Seconds from a ``Retry-After`` header (seconds or an HTTP date), capped at 24 h; ``None`` if unusable."""
    if not value:
        return None
    value = value.strip()
    try:
        if value.isascii() and value.isdigit():
            seconds = float(value)
        else:
            when = email.utils.parsedate_to_datetime(value)
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            seconds = when.timestamp() - (now if now is not None else time.time())
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if not math.isfinite(seconds):
        return None
    return min(max(seconds, 0.0), MAX_RETRY_AFTER)


@sensitive_variables("payload")
def _body(config: IndexNowConfig, host: str, urls: list[str], key_location: str | None) -> bytes:
    payload: dict = {"host": host, "key": config.key, "urlList": urls}
    if key_location:
        payload["keyLocation"] = key_location
    return json.dumps(payload, ensure_ascii=True).encode("utf-8")


def _check_urls(host: str, urls: list[str]) -> None:
    if not urls or len(urls) > MAX_URLS_PER_REQUEST:
        raise ValueError(f"post_urls() takes 1 to {MAX_URLS_PER_REQUEST} URLs, not {len(urls)}")
    for url in urls:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or parts.netloc.lower() != host.lower():
            raise ValueError("post_urls(): every URL must be an http(s) URL on the batch host")


def post_urls(
    host: str,
    urls: list[str],
    *,
    key_location: str | None = None,
    config: IndexNowConfig | None = None,
    opener: urllib.request.OpenerDirector | None = None,
) -> SubmitResult:
    """POST ``urls`` (all on ``host``) to the configured endpoint; never raises for a network failure.

    Raises ``ValueError`` only for a programming error: no URL, too many, or a URL
    on another host. Returns a result without any request while IndexNow is
    off or the indexing guard covers ``host``.
    """
    from ..guard import indexing_blocked

    config = config if config is not None else indexnow_config()
    _check_urls(host, urls)
    if not config.enabled:
        return SubmitResult(None, error="IndexNow is not configured")
    if indexing_blocked(host=host):
        return SubmitResult(None, error="indexing guard is on for this host")
    endpoint = ENDPOINTS[config.endpoint]
    request = urllib.request.Request(
        endpoint,
        data=_body(config, host, urls, key_location),
        method="POST",
        headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": user_agent()},
    )
    started = time.monotonic()
    result = _send(opener or _opener(), request, config.timeout)
    result = SubmitResult(result.status, result.retry_after, result.error, len(urls), time.monotonic() - started)
    logger.info(
        "seo_suite: IndexNow %s host=%s urls=%d status=%s%s time=%.2fs",
        config.endpoint,
        host,
        result.urls,
        result.status if result.status is not None else "-",
        f" ({result.error})" if result.error else "",
        result.elapsed,
    )
    return result


def _send(opener, request, timeout: float) -> SubmitResult:
    try:
        with opener.open(request, timeout=timeout) as response:
            response.read(MAX_RESPONSE_BYTES)
            return SubmitResult(response.status)
    except urllib.error.HTTPError as exc:
        error = "redirect not followed" if 300 <= exc.code < 400 else ""
        try:
            return SubmitResult(exc.code, parse_retry_after(exc.headers.get("Retry-After")), error)
        except Exception:  # noqa: BLE001 - an odd header must not hide the status
            return SubmitResult(exc.code, None, error)
        finally:
            exc.close()
    except Exception as exc:  # noqa: BLE001 - URLError, timeouts, TLS, http.client errors and anything else
        # The type only: an exception's text can carry the request URL (no key: the key is in the body).
        return SubmitResult(None, error=type(exc).__name__)
