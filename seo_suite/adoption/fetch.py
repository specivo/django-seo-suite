"""How ``seo_snapshot`` asks for a URL: in-process through Django's WSGI handler, or over HTTP.

**In-process** (the default, :class:`InProcessFetcher`): a ``WSGIHandler`` runs the project's
real URLconf and middleware without a network, on requests built by ``RequestFactory`` (no
cookies, so nothing carries from one URL to the next). Each request:

- runs inside ``transaction.atomic()`` on every database alias and is rolled back, so
  rows a view writes (the 404 log, automatic redirects, a view's own counters) are
  undone and ``on_commit`` callbacks never run;
- carries ``request.META["SEO_SUITE_CHECK"] = "1"`` (not an ``HTTP_*`` key, so a visitor
  cannot send it). The redirect manager's hit counts and the 404 log skip such
  requests; hit counts are kept in process memory, which a rollback cannot undo;
- sends ``User-Agent: django-seo-suite-snapshot/<version>``;
- is never followed when it redirects (the record holds the ``Location``).

For the run, e-mail goes to Django's dummy backend (discarded) and ``django.request`` log records
of these requests are dropped, so a 500 found by the snapshot does not mail the admins.

What a rollback cannot undo, and the docs list: cache writes (sessions in the cache,
view caches, throttles), files a view writes, outbound calls a view makes, tables on a
non-transactional engine (MySQL MyISAM), sequences and ``AUTO_INCREMENT`` counters
(a rolled-back insert still uses a number), and other in-memory state of the process.

A request that closes a database connection (after which Django would autocommit)
stops the run with :class:`ContainmentLost`. Signals such as ``got_request_exception``
still fire, so an error tracker (Sentry) still receives a 500 the snapshot finds.

**HTTP** (:class:`HttpFetcher`, ``--base-url``): ``urllib`` against one host only. Paths
from the URL list are joined to the base URL; a URL naming another host, or a path with
a ``.``/``..`` segment, is never requested. Redirects are not followed, and proxy
settings of the environment are ignored unless ``--use-env-proxy``. A polite rate limit (requests per second, shared
by all workers) and a small worker pool, a timeout per request, and a cap on the
bytes read per response (the rest of a longer body is not read; ``truncated``).
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from email.message import Message
from urllib.parse import urlsplit

from .. import __version__
from .records import record_from_response

__all__ = [
    "CHECK_REQUEST_META",
    "ContainmentLost",
    "FetchOptions",
    "Fetched",
    "HttpFetcher",
    "InProcessFetcher",
    "user_agent",
]

logger = logging.getLogger("seo_suite")

#: ``request.META`` key of the package's own requests (shared with ``seo_check``).
CHECK_REQUEST_META = "SEO_SUITE_CHECK"
DEFAULT_MAX_BYTES = 5_000_000
#: Bytes of robots.txt read (Google reads the first 500 KiB).
ROBOTS_TXT_BYTES = 512_000


def user_agent() -> str:
    return f"django-seo-suite-snapshot/{__version__} (+https://pypi.org/project/django-seo-suite/)"


@dataclass(frozen=True)
class FetchOptions:
    """Options shared by both fetchers."""

    host: str = "localhost"
    secure: bool = True
    max_bytes: int = DEFAULT_MAX_BYTES
    timeout: float = 10.0
    rate: float = 2.0
    concurrency: int = 1
    use_env_proxy: bool = False
    #: ``User-Agent`` of the requests; ``None``: the snapshot's (:func:`user_agent`).
    agent: str | None = None

    @property
    def user_agent(self) -> str:
        return self.agent or user_agent()


@dataclass(frozen=True)
class Fetched:
    """One response as read: status (``None`` when the request failed), lower-cased headers, decoded body.

    ``body`` is ``None`` when nothing was read; ``truncated``: the body was longer than ``max_bytes``.
    """

    url: str
    status: int | None
    headers: dict = field(default_factory=dict)
    body: str | None = None
    error: str | None = None
    truncated: bool = False

    def record(self) -> dict:
        """The snapshot record of this response."""
        if self.status is None and self.error is not None:
            return {"url": self.url, "status": None, "error": self.error}
        record = record_from_response(self.url, self.status, self.headers, self.body)
        if self.truncated:
            record["truncated"] = True
        return record


def _decode(body: bytes, content_type: str) -> str:
    message = Message()
    message["content-type"] = content_type or "text/html"
    charset = message.get_content_charset() or "utf-8"
    try:
        return body.decode(charset, "replace")
    except LookupError:
        return body.decode("utf-8", "replace")


# -- in-process ----------------------------------------------------------------------------------
_DUMMY_EMAIL_BACKEND = "django.core.mail.backends.dummy.EmailBackend"


def _no_email_settings() -> dict:
    """Settings under which nothing the checked views do sends email."""
    import django
    from django.conf import settings

    if django.VERSION < (6, 1):
        return {"EMAIL_BACKEND": _DUMMY_EMAIL_BACKEND}
    # Django 6.1 deprecates EMAIL_BACKEND in favour of MAILERS.
    aliases = getattr(settings, "MAILERS", None) or {"default": {}}
    return {"MAILERS": {alias: {"BACKEND": _DUMMY_EMAIL_BACKEND} for alias in aliases}}


class _DropCheckRequests(logging.Filter):
    """Drop ``django.request`` records of the package's own requests (no admin mail for a found 500)."""

    def filter(self, record: logging.LogRecord) -> bool:
        request = getattr(record, "request", None)
        meta = getattr(request, "META", None) or {}
        return not meta.get(CHECK_REQUEST_META)


class ContainmentLost(Exception):
    """A request closed a database connection, so its later writes escaped the rollback: the run stops."""


def _keep_open(connection) -> Callable[[], None]:
    """Make ``close_old_connections`` (sent by ``request_finished`` when a response closes) skip
    ``connection`` until the returned undo runs.

    Inside the rollback transaction the connection's autocommit differs from its settings, so
    the receiver would close it, and the transaction with it, on any file or server database.
    Disconnecting the receiver is not enough: something else (``django.test.Client`` does, in its
    streaming wrapper) may reconnect it while the response closes, before the signal is sent.
    """
    connection.close_if_unusable_or_obsolete = lambda: None
    return lambda: connection.__dict__.pop("close_if_unusable_or_obsolete", None)


@contextlib.contextmanager
def rolled_back():
    """Every database alias in ``atomic()``, rolled back at the end whatever happened."""
    from django.db import connections, transaction

    with contextlib.ExitStack() as stack:
        aliases = list(connections)
        for alias in aliases:
            stack.enter_context(transaction.atomic(using=alias))
            stack.callback(_keep_open(connections[alias]))
        try:
            yield
        finally:
            lost = [
                alias
                for alias in aliases
                if not connections[alias].in_atomic_block or connections[alias].closed_in_transaction
            ]
            if lost:  # a view closed the connection: what it wrote afterwards was committed
                raise ContainmentLost(", ".join(lost))
            for alias in aliases:
                transaction.set_rollback(True, using=alias)


class InProcessFetcher:
    """Ask the project itself: a ``WSGIHandler`` with the project's middleware. Use as a context manager.

    Not ``django.test.Client``: on every request its handler disconnects and reconnects
    ``close_old_connections``, and each reconnect leaves a ``weakref.finalize`` on that module-level
    function for the life of the process (a few hundred bytes a request, 68 MB at 100,000 URLs).
    """

    def __init__(self, options: FetchOptions):
        from django.core.handlers.wsgi import WSGIHandler
        from django.test import RequestFactory

        self.options = options
        self.factory = RequestFactory(HTTP_HOST=options.host, HTTP_USER_AGENT=options.user_agent)
        self.handler = WSGIHandler()
        self._stack = contextlib.ExitStack()

    def _get(self, target: str):
        """One GET through the middleware; no cookies are kept, so nothing carries to the next URL."""
        environ = self.factory.get(target, secure=self.options.secure, **{CHECK_REQUEST_META: "1"}).environ
        return self.handler(environ, lambda status, headers, exc_info=None: None)

    def __enter__(self):
        from django.test.utils import override_settings

        self._stack.enter_context(override_settings(**_no_email_settings()))
        log_filter = _DropCheckRequests()
        request_logger = logging.getLogger("django.request")
        request_logger.addFilter(log_filter)
        self._stack.callback(request_logger.removeFilter, log_filter)
        return self

    def __exit__(self, *exc):
        self._stack.close()

    def url_for(self, target: str) -> str:
        return f"{'https' if self.options.secure else 'http'}://{self.options.host}{target}"

    def fetch(self, target: str) -> dict:
        return self.fetch_response(target).record()

    def fetch_response(self, target: str) -> Fetched:
        """One GET, rolled back; :class:`ContainmentLost` propagates, any other failure becomes ``error``."""
        url = self.url_for(target)
        try:
            with rolled_back():
                response = self._get(target)
                body = self._body(response)
        except ContainmentLost:
            raise
        except Exception as exc:  # noqa: BLE001 - one failing URL must not stop the run
            logger.debug("seo_suite: request of %s failed", target, exc_info=True)
            return Fetched(url, None, error=f"{type(exc).__name__}: {exc}"[:300])
        headers: dict[str, list[str]] = {}
        for name, value in response.items():
            headers.setdefault(name.lower(), []).append(value)
        content_type = response.get("Content-Type", "")
        truncated = len(body) > self.options.max_bytes
        return Fetched(url, response.status_code, headers, _decode(body, content_type), truncated=truncated)

    def _body(self, response) -> bytes:
        limit = self.options.max_bytes
        try:
            if getattr(response, "streaming", False):
                chunks, size = [], 0
                for chunk in response.streaming_content:
                    chunks.append(chunk)
                    size += len(chunk)
                    if size > limit:
                        break
                return b"".join(chunks)[: limit + 1]
            return bytes(response.content[: limit + 1])
        finally:
            response.close()

    def fetch_many(self, targets: list[str]) -> list[dict]:
        return [self.fetch(target) for target in targets]

    def fetch_text(self, target: str) -> tuple[int, str] | None:
        """``(status, text)`` of a plain-text resource such as ``/robots.txt``; ``None`` on failure."""
        try:
            with rolled_back():
                response = self._get(target)
                body = self._body(response)
        except Exception:  # noqa: BLE001
            logger.debug("seo_suite: snapshot of %s failed", target, exc_info=True)
            return None
        return response.status_code, _decode(body[:ROBOTS_TXT_BYTES], response.get("Content-Type", "text/plain"))


# -- HTTP --------------------------------------------------------------------------------------
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # the 3xx response itself is the result (urllib raises it as HTTPError)


def _plain_path(target: str) -> bool:
    """A path on the base URL: starts with one ``/``, no ``.``/``..`` segment that could leave a prefix."""
    if not target.startswith("/") or target.startswith("//"):
        return False
    segments = target.split("?", 1)[0].lower().replace("%2e", ".").split("/")
    return not any(segment in (".", "..") for segment in segments)


def build_opener(*, use_env_proxy: bool = False) -> urllib.request.OpenerDirector:
    """An opener that follows no redirect and, unless asked, ignores proxy settings of the environment."""
    proxies = urllib.request.ProxyHandler() if use_env_proxy else urllib.request.ProxyHandler({})
    return urllib.request.build_opener(proxies, _NoRedirect)


class RateLimiter:
    """At most ``rate`` starts per second across threads."""

    def __init__(self, rate: float):
        self.interval = 1.0 / rate if rate > 0 else 0.0
        self._next = 0.0
        self._lock = threading.Lock()

    def wait(self) -> None:
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next)
            self._next = start + self.interval
        if start > now:
            time.sleep(start - now)


def parse_base_url(base_url: str) -> tuple[str, str, str]:
    """``(scheme, netloc, path prefix)`` of ``--base-url``. Raises ``ValueError``."""
    parts = urlsplit(base_url or "")
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("--base-url must be an http(s) URL with a host")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("--base-url must not hold credentials, a query or a fragment")
    return parts.scheme, parts.netloc.lower(), parts.path.rstrip("/")


class HttpFetcher:
    """Fetch paths from one host over HTTP. ``opener`` is replaceable (tests)."""

    def __init__(self, base_url: str, options: FetchOptions, opener=None):
        self.scheme, self.netloc, self.prefix = parse_base_url(base_url)
        self.host = urlsplit(base_url).hostname
        self.options = options
        self.opener = opener or build_opener(use_env_proxy=options.use_env_proxy)
        self.limiter = RateLimiter(options.rate)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def url_for(self, target: str) -> str:
        return f"{self.scheme}://{self.netloc}{self.prefix}{target}"

    def fetch(self, target: str) -> dict:
        return self.fetch_response(target).record()

    def fetch_response(self, target: str) -> Fetched:
        url = self.url_for(target)
        if not _plain_path(target) or urlsplit(url).hostname != self.host:
            return Fetched(url, None, error="refused: not a path on the base URL's host")
        self.limiter.wait()
        request = urllib.request.Request(
            url, headers={"User-Agent": self.options.user_agent, "Accept": "text/html,*/*;q=0.5"}
        )
        try:
            response = self.opener.open(request, timeout=self.options.timeout)
        except urllib.error.HTTPError as error:  # 3xx (not followed), 4xx and 5xx
            response = error
        except Exception as exc:  # noqa: BLE001 - network errors of every kind become a failed record
            return Fetched(url, None, error=f"{type(exc).__name__}: {exc}"[:300])
        try:
            return self._read(url, response)
        except Exception as exc:  # noqa: BLE001 - a body that breaks mid-read
            return Fetched(url, None, error=f"{type(exc).__name__}: {exc}"[:300])
        finally:
            with contextlib.suppress(Exception):
                response.close()

    def fetch_text(self, target: str) -> tuple[int, str] | None:
        """``(status, text)`` of a plain-text resource such as ``/robots.txt``; ``None`` on failure."""
        self.limiter.wait()
        request = urllib.request.Request(self.url_for(target), headers={"User-Agent": self.options.user_agent})
        try:
            response = self.opener.open(request, timeout=self.options.timeout)
        except urllib.error.HTTPError as error:
            response = error
        except Exception:  # noqa: BLE001
            return None
        try:
            status = getattr(response, "status", None) or response.getcode()
            body = response.read(ROBOTS_TXT_BYTES) or b""
            return status, _decode(body, response.headers.get("Content-Type", "text/plain"))
        except Exception:  # noqa: BLE001
            return None
        finally:
            with contextlib.suppress(Exception):
                response.close()

    def _read(self, url: str, response) -> Fetched:
        status = getattr(response, "status", None) or response.getcode()
        message = response.headers
        headers = {name.lower(): list(message.get_all(name) or []) for name in set(message.keys())}
        body = response.read(self.options.max_bytes + 1) or b""
        content_type = message.get("Content-Type", "")
        return Fetched(
            url, status, headers, _decode(body[: self.options.max_bytes], content_type),
            truncated=len(body) > self.options.max_bytes,
        )  # fmt: skip

    def fetch_many(self, targets: list[str]) -> list[dict]:
        if self.options.concurrency <= 1:
            return [self.fetch(target) for target in targets]
        with ThreadPoolExecutor(max_workers=self.options.concurrency) as pool:
            return list(pool.map(self.fetch, targets))
