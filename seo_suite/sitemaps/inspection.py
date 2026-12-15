"""Shared parts of the sitemap explain tools (``seo_sitemap explain`` / ``coverage``, the admin page).

Internal. :func:`read_only` refuses every data write while the tools run,
:func:`parse_target` turns a URL or path into the site and path a sitemap
would list, :func:`walk` reads a section's items in keyset chunks, and
:class:`Redactor` keeps the hidden sitemap secret out of the output.
"""

from __future__ import annotations

import re
import types
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlsplit

from django.apps import apps
from django.conf import settings
from django.db import connections
from django.db.models import QuerySet

from ..conf import get_settings

#: Longest URL or path accepted (Google's limit for ``<loc>``).
MAX_PATH_LENGTH = 2048
#: Items read per query by :func:`walk`.
CHUNK_SIZE = 1000
#: What the output prints instead of a value that names a hidden sitemap.
HIDDEN_MARK = "[hidden sitemap path]"

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class TargetError(ValueError):
    """A URL, host, site or language the tools cannot explain (exit code 1)."""


class ReadOnlyViolation(RuntimeError):
    """Code run by the explain tools tried to write to the database."""


# -- read only ------------------------------------------------------------------------------

#: First words of statements that read, or manage a transaction or the session.
_READ_WORDS = frozenset(
    {"select", "with", "explain", "show", "pragma", "set", "savepoint", "release", "rollback", "begin", "commit"}
)
_WRITE_IN_WITH = re.compile(r"\b(insert|update|delete|merge)\b", re.IGNORECASE)
_EXPLAIN_ANALYZE = re.compile(r"^explain\s+(\(\s*)?analy[sz]e\b", re.IGNORECASE)


def _cache_tables() -> tuple[str, ...]:
    """Tables of ``DatabaseCache`` backends: reading a cache may delete expired rows there."""
    return tuple(
        str(config.get("LOCATION"))
        for config in getattr(settings, "CACHES", {}).values()
        if str(config.get("BACKEND", "")).endswith("DatabaseCache") and config.get("LOCATION")
    )


def _cache_writes(connection, tables: tuple[str, ...]):
    """A pattern matching a write whose target is exactly one of ``tables``, or ``None``."""
    if not tables:
        return None
    names = "|".join(
        re.escape(name) for table in tables for name in {table, connection.ops.quote_name(table), f'"{table}"'}
    )
    return re.compile(rf"^(insert\s+into|update|delete\s+from)\s+({names})(\s|\(|$)", re.IGNORECASE)


class _RefuseWrites:
    """The ``execute_wrapper`` of :func:`read_only`; ``violations`` lists every statement it refused.

    The list matters because the package catches exceptions of broken
    providers and hooks so that a page still renders: a refused write may be
    swallowed there, and the tools must still fail.
    """

    def __init__(self) -> None:
        self.cache_tables = _cache_tables()
        self.violations: list[str] = []
        self._patterns: dict[str, Any] = {}

    def _cache_write(self, context, text: str) -> bool:
        connection = context["connection"]
        if connection.alias not in self._patterns:
            self._patterns[connection.alias] = _cache_writes(connection, self.cache_tables)
        pattern = self._patterns[connection.alias]
        return pattern is not None and pattern.match(text) is not None

    def __call__(self, execute, sql, params, many, context):
        text = sql if isinstance(sql, str) else str(sql)
        stripped = text.lstrip(" \t\r\n(")
        word = stripped.split(None, 1)[0].lower() if stripped else ""
        allowed = (
            word in _READ_WORDS
            and not (word == "with" and _WRITE_IN_WITH.search(text))
            and not (word == "explain" and _EXPLAIN_ANALYZE.match(stripped))
        )
        if not allowed and not self._cache_write(context, stripped):
            self.violations.append(word.upper() or "SQL")
            raise ReadOnlyViolation(violation_message(word.upper() or "SQL"))
        return execute(sql, params, many, context)


def violation_message(statement: str) -> str:
    return (
        f"the sitemap explain tools are read-only, but the project's code ran a {statement} "
        "statement (from items(), include_item(), get_absolute_url(), images() or a provider)"
    )


@contextmanager
def read_only():
    """Raise :class:`ReadOnlyViolation` on any statement that is not a read, on every database alias.

    Yields the guard: check ``guard.violations`` afterwards, since the
    package's error handling may have swallowed the exception (see
    :class:`_RefuseWrites`). A write to a ``DatabaseCache`` table is let
    through: a cache lookup may expire rows. Not caught: writes hidden in a
    function call of a ``SELECT`` (``nextval()``) or ``SELECT ... INTO``.
    """
    guard = _RefuseWrites()
    with ExitStack() as stack:
        for alias in connections:
            stack.enter_context(connections[alias].execute_wrapper(guard))
        yield guard


@dataclass(frozen=True)
class Scope:
    """What the tools read: some sections or all, hidden ones too, and their bounds.

    ``limit``: items read (per section for explain, over the run for coverage).
    ``include_hidden`` also lets hidden sitemap paths into the output.
    """

    sections: tuple[str, ...] | None = None
    include_hidden: bool = False
    max_seconds: float | None = None
    limit: int | None = None


# -- the URL to explain -------------------------------------------------------------------------


@dataclass(frozen=True)
class Target:
    """What to explain: a decoded path (with its query), the site, its domain and the language."""

    path: str
    domain: str
    site: Any
    site_id: Any
    language: str | None


def default_domain() -> str | None:
    """``CANONICAL_DOMAIN``, else the current ``Site``'s domain, else ``None``."""
    domain = get_settings()["CANONICAL_DOMAIN"]
    if domain:
        return str(domain)
    if apps.is_installed("django.contrib.sites"):
        from django.contrib.sites.models import Site

        site = Site.objects.filter(pk=getattr(settings, "SITE_ID", None)).first()
        return site.domain if site is not None else None
    return None


def _known_host(host: str) -> bool:
    from django.http.request import validate_host

    canonical = get_settings()["CANONICAL_DOMAIN"]
    if canonical and host.lower() == str(canonical).lower():
        return True
    allowed = list(settings.ALLOWED_HOSTS)
    if settings.DEBUG and not allowed:
        allowed = [".localhost", "127.0.0.1", "[::1]"]
    return validate_host(host.rsplit(":", 1)[0] if not host.endswith("]") else host, allowed)


def _site_object(domain: str, site_id=None):
    namespace = types.SimpleNamespace(domain=domain, name=domain)
    if site_id is not None:
        namespace.id = site_id
    return namespace


def _site_model():
    """``django.contrib.sites``' ``Site`` model, or ``None`` when the app is not installed."""
    if not apps.is_installed("django.contrib.sites"):
        return None
    from django.contrib.sites.models import Site

    return Site


def _site_by_id(site_id: int, host: str | None, fallback_host: str | None):
    site_model = _site_model()
    if site_model is None:
        if host and not _known_host(host):
            raise TargetError(f"unknown host {host}: it is not CANONICAL_DOMAIN or in ALLOWED_HOSTS")
        domain = host or default_domain() or fallback_host
        if not domain:
            raise TargetError("no domain: give a full URL or set SEO_SUITE['CANONICAL_DOMAIN']")
        return _site_object(domain, site_id), domain
    site = site_model.objects.filter(pk=site_id).first()
    if site is None:
        raise TargetError(f"there is no Site with id {site_id}")
    if host and site.domain.lower() != host.lower():
        raise TargetError(f"the host {host} is not the domain of site {site_id} ({site.domain})")
    return site, site.domain


def _site_by_domain(domain: str):
    site_model = _site_model()
    return site_model.objects.filter(domain__iexact=domain).first() if site_model is not None else None


def resolve_site(host: str | None, site_id: int | None = None, fallback_host: str | None = None):
    """``(site, domain)`` for a host from the URL and/or ``--site``; :class:`TargetError` when unknown."""
    if site_id is not None:
        return _site_by_id(site_id, host, fallback_host)
    if host:
        site = _site_by_domain(host)
        if site is not None:
            return site, site.domain
        if not _known_host(host):
            raise TargetError(f"unknown host {host}: it is not CANONICAL_DOMAIN, a Site's domain or in ALLOWED_HOSTS")
        return _site_object(host), host
    domain = default_domain() or fallback_host
    if not domain:
        raise TargetError("no domain: give a full URL, --site, or set SEO_SUITE['CANONICAL_DOMAIN']")
    site = _site_by_domain(domain)
    return (site, site.domain) if site is not None else (_site_object(domain), domain)


def _language(language: str | None, path: str) -> str | None:
    from django.utils.translation import get_language_from_path

    codes = {code for code, _name in getattr(settings, "LANGUAGES", ())}
    if language:
        if language not in codes:
            raise TargetError(f"unknown language {language!r}: use a code from settings.LANGUAGES")
        return language
    if not settings.USE_I18N:
        return None
    return get_language_from_path(path)


def _split(value: str):
    """``(host or None, decoded path with query)`` of a URL or path; :class:`TargetError` when unusable."""
    if not value:
        raise TargetError("give a path starting with '/' or a full http(s) URL")
    if len(value) > MAX_PATH_LENGTH:
        raise TargetError(f"the URL is longer than {MAX_PATH_LENGTH} characters")
    if _CONTROL.search(value):
        raise TargetError("the URL contains control characters")
    try:
        parts = urlsplit(value)
    except ValueError as exc:
        raise TargetError(f"not a URL: {exc}") from None
    host = None
    if parts.scheme or value.startswith("//"):
        if parts.scheme and parts.scheme.lower() not in ("http", "https"):
            raise TargetError(f"only http(s) URLs can be explained, not {parts.scheme}:")
        if not parts.netloc or "@" in parts.netloc:
            raise TargetError("the URL needs a host and no credentials")
        host = parts.netloc.lower()
    elif not value.startswith("/"):
        raise TargetError("give a path starting with '/' or a full http(s) URL")
    path = unquote(parts.path) or "/"
    return host, f"{path}?{parts.query}" if parts.query else path


def parse_target(
    url_or_path: str,
    *,
    site_id: int | None = None,
    language: str | None = None,
    fallback_host: str | None = None,
) -> Target:
    """The :class:`Target` for a full URL (cut to its path; the host must be known) or a path.

    Nothing is fetched. The path is percent-decoded, as ``get_absolute_url()``
    returns it. Raises :class:`TargetError` for a bad value.
    """
    host, path = _split((url_or_path or "").strip())
    site, domain = resolve_site(host, site_id, fallback_host)
    if site_id is None:
        from .base import SeoSitemap

        site_id = SeoSitemap.get_seo_site_id(None, site)  # the method reads only ``site``
    return Target(path=path, domain=domain, site=site, site_id=site_id, language=_language(language, path))


def same_path(location: str | None, path: str) -> bool:
    """Whether ``location`` (a ``get_absolute_url()`` value or a ``<loc>`` path) is ``path``."""
    if not isinstance(location, str):
        return False
    if location.startswith(("http://", "https://", "//")):
        parts = urlsplit(location)
        location = f"{parts.path}?{parts.query}" if parts.query else parts.path
    return unquote(location) == path


# -- reading items ------------------------------------------------------------------------------


def _orderable_by_pk(items: QuerySet) -> bool:
    query = items.query
    if query.is_sliced or query.combinator or query.distinct_fields:
        return False
    return type(items.model._meta.pk).__name__ != "CompositePrimaryKey"


def _sizer(chunk_size) -> Callable[[], int]:
    return chunk_size if callable(chunk_size) else (lambda: chunk_size)


def _keyed_chunks(items: QuerySet, size: Callable[[], int]) -> Iterator[list]:
    source = items.order_by("pk")
    last = None
    while True:
        wanted = size()
        window = source if last is None else source.filter(pk__gt=last)
        chunk = list(window[:wanted])
        if chunk:
            yield chunk
        if len(chunk) < wanted:
            return
        last = chunk[-1].pk


def _streamed_chunks(iterator, size: Callable[[], int]) -> Iterator[list]:
    chunk: list = []
    wanted = size()
    for item in iterator:
        chunk.append(item)
        if len(chunk) >= wanted:
            yield chunk
            chunk = []
            wanted = size()
    if chunk:
        yield chunk


def walk(items, chunk_size: int | Callable[[], int] = CHUNK_SIZE) -> Iterator[list]:
    """``items`` in lists of at most ``chunk_size``, one query each, memory bounded.

    A queryset is read by primary key (``pk > last ORDER BY pk LIMIT n``):
    the order of the section does not matter for a search or a count. A sliced,
    combined or ``distinct(fields)`` queryset is streamed with ``iterator()``, a
    list as it is. ``chunk_size`` may be a callable asked before each chunk, so
    a caller near its item limit reads no more than it needs.
    """
    size = _sizer(chunk_size)
    if isinstance(items, QuerySet) and _orderable_by_pk(items):
        return _keyed_chunks(items, size)
    iterator = items.iterator(chunk_size=CHUNK_SIZE) if isinstance(items, QuerySet) else iter(items)
    return _streamed_chunks(iterator, size)


def section_items(sitemap):
    """What a section lists from: ``_seo_items()`` for a ``SeoSitemap`` (a news section's window), else ``items()``."""
    from .base import SeoSitemap

    return sitemap._seo_items() if isinstance(sitemap, SeoSitemap) else sitemap.items()


@dataclass
class Sections:
    """The sections to read: usable instances, the hidden ones left out and the broken ones."""

    found: dict
    hidden_skipped: int
    hidden: frozenset
    broken: dict  # name -> why it cannot be used


def sections(*, include_hidden: bool, names: Iterable[str] | None = None) -> Sections:
    """The :class:`Sections` to read; :class:`TargetError` for an unknown or hidden name.

    A section that cannot be loaded or instantiated is in ``broken`` so that
    the report says so, instead of silently counting less.
    """
    from .discovery import get_sitemaps, sitemap_sections

    every = sitemap_sections()
    hidden = frozenset(section.name for section in every if section.hidden)
    found = get_sitemaps(include_hidden=include_hidden)
    wanted = list(names or ())
    for name in wanted:
        if name in hidden and not include_hidden:
            raise TargetError(f"section {name!r} is hidden; add --show-hidden to explain it")
        if name not in found:
            raise TargetError(f"there is no usable section {name!r} in SEO_SUITE['SITEMAPS']")
    if wanted:
        return Sections({name: found[name] for name in wanted}, 0, hidden, {})
    broken = {
        str(section.name): section.error or "the sitemap class could not be instantiated (see the seo_suite log)"
        for section in every
        if section.name not in found and (include_hidden or not section.hidden)
    }
    return Sections(found, 0 if include_hidden else len(hidden), hidden, broken)


# -- the hidden sitemap secret -------------------------------------------------------------------


class Redactor:
    """Replace values that name a hidden sitemap's path (any encoding) unless ``show_hidden``."""

    def __init__(self, show_hidden: bool = False) -> None:
        from .hidden import hidden_sitemaps

        self.config = hidden_sitemaps()
        self.active = not show_hidden and self.config.configured

    def __call__(self, value):
        from .hidden import reveals_hidden

        if self.active and isinstance(value, str) and reveals_hidden(value, self.config, anywhere=True):
            return HIDDEN_MARK
        return value

    def path_of(self, section: str) -> str | None:
        """The mounted hidden path of ``section`` (only when the secret may be shown)."""
        if self.active:
            return None
        return self.config.section_paths.get(section)
