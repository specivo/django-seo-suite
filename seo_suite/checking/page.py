"""The evaluated page a rule looks at: :class:`Page` (public, read-only)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import cached_property
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin, urlsplit

from ..robots import RobotsDirectives

if TYPE_CHECKING:  # a request must not import the HTML parser
    from ..htmlpage import PageData

__all__ = ["Page"]


def _split_header(value: str) -> tuple[str | None, str]:
    from ..adoption.records import split_robots_header

    return split_robots_header(value)


@dataclass(frozen=True, eq=False)
class Page:
    """One URL as ``seo_check`` saw it. Read-only, ``head`` included: every rule sees the same page.

    - ``url``: the absolute URL asked for; ``path``: its path and query.
    - ``mode``: ``"resolve"``, ``"render"`` or ``"http"``.
    - ``status``: HTTP status, ``None`` in resolve mode or when the request failed (``error``).
    - ``headers``: lower-cased name -> tuple of values (empty in resolve mode).
    - ``redirect_to``: ``Location`` of a 3xx answer, as sent.
    - ``head``: the :class:`~seo_suite.htmlpage.PageData` that
      :func:`~seo_suite.htmlpage.parse_page` read from the body (in resolve mode, built
      from the resolved metadata, JSON-LD serialised as the template tag writes it;
      ``head.jsonld`` blocks carry ``text``); ``None`` when there is no HTML or the body
      was over ``MAX_PAGE_BYTES`` (``truncated``).
    - ``html``: the body text (``None`` when not HTML, too large, or in resolve mode).
    - ``metadata``: the ``FinalizedSeoMetadata`` (resolve mode only).
    - ``origins``: the URL sources that listed it (``"sitemaps"``, ``"seopath"``, ...).
    - ``in_sitemap``: listed in a sitemap section (``None``: sitemaps were not read).
    - ``section``, ``listed_host``: the sitemap section and the host its ``<loc>`` named.
    - ``pattern``: the URL pattern (Django route) used to group the report.

    Adding a field is minor.
    """

    url: str
    path: str
    mode: str
    status: int | None = None
    headers: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    redirect_to: str | None = None
    head: PageData | None = None
    html: str | None = None
    metadata: Any = None
    origins: frozenset = frozenset()
    in_sitemap: bool | None = None
    section: str | None = None
    listed_host: str | None = None
    pattern: str = ""
    error: str | None = None
    truncated: bool = False

    def header(self, name: str) -> tuple[str, ...]:
        return tuple(self.headers.get(name.lower(), ()))

    # -- answers -------------------------------------------------------------------------
    @property
    def answered(self) -> bool:
        """A usable answer: a status (render, http) or resolved metadata (resolve)."""
        return self.status is not None if self.mode != "resolve" else self.error is None

    @property
    def ok(self) -> bool:
        """Status 200 (render, http), or metadata resolved (resolve)."""
        return self.status == 200 if self.mode != "resolve" else self.error is None

    # -- robots --------------------------------------------------------------------------
    @cached_property
    def _header_robots(self) -> tuple[list[str], dict[str, list[str]]]:
        generic: list[str] = []
        scoped: dict[str, list[str]] = {}
        for value in self.header("x-robots-tag"):
            crawler, directives = _split_header(str(value))
            if crawler is None:
                generic.append(directives)
            else:
                scoped.setdefault(crawler, []).append(directives)
        return generic, scoped

    def meta_robots(self, agent: str | None = None) -> RobotsDirectives:
        """The ``<meta name="robots">`` values (with ``agent``: also ``<meta name="<agent>">``), combined."""
        values = list(self.head.robots) if self.head is not None else []
        if agent and self.head is not None:
            values += self.head.bot_robots.get(agent.lower(), [])
        return _combine(values)

    def header_robots(self, agent: str | None = None) -> RobotsDirectives:
        """The ``X-Robots-Tag`` values for every crawler (with ``agent``: also those scoped to it), combined."""
        generic, scoped = self._header_robots
        return _combine(generic + (scoped.get(agent.lower(), []) if agent else []))

    def robots(self, agent: str | None = None) -> RobotsDirectives:
        """Meta tags and headers together, the restrictive way search engines combine them."""
        return self.meta_robots(agent) | self.header_robots(agent)

    @cached_property
    def noindex(self) -> bool:
        """Noindex for every crawler or for Googlebot."""
        return self.robots().is_noindex or self.robots("googlebot").is_noindex

    # -- canonical -----------------------------------------------------------------------
    @cached_property
    def canonical(self) -> str | None:
        """The first canonical, made absolute against the page URL."""
        if self.head is None or not self.head.canonical:
            return None
        try:
            return urljoin(self.url, self.head.canonical)
        except ValueError:
            return self.head.canonical

    @cached_property
    def canonical_is_self(self) -> bool:
        """No canonical, or one naming this URL: path and query (a trailing slash counts), on
        the same host, or on the checked host or ``CANONICAL_DOMAIN`` (so a staging copy whose
        canonicals name production is matched)."""
        if self.canonical is None:
            return True
        return _same_url(self.canonical, self.url)

    @property
    def indexable(self) -> bool:
        """A 200 page (metadata in resolve mode) that is not noindex and is its own canonical."""
        return self.ok and not self.noindex and self.canonical_is_self

    @property
    def expired(self) -> bool:
        """``unavailable_after`` (meta or header, any crawler) is in the past."""
        when = self.robots().unavailable_after or self.robots("googlebot").unavailable_after
        return when is not None and when < datetime.now(timezone.utc)


def _combine(values) -> RobotsDirectives:
    result = RobotsDirectives()
    for value in values:
        result = result | RobotsDirectives.parse(value)
    return result


def _own_hosts(page_host: str) -> set[str]:
    """The hosts that name this site's copy of a page: the checked one and ``CANONICAL_DOMAIN``."""
    from ..conf import get_settings

    canonical = str(get_settings().get("CANONICAL_DOMAIN") or "").lower().rstrip(".")
    return {page_host, canonical} - {""}


def _same_url(a: str, b: str) -> bool:
    from ..adoption.records import url_key

    try:
        pa, pb = urlsplit(a), urlsplit(b)
    except ValueError:
        return a == b
    host_a, host_b = (pa.hostname or "").lower(), (pb.hostname or "").lower()
    if host_a != host_b and not {host_a, host_b} <= _own_hosts(host_b):
        return False
    return url_key(a, keep_slash=True) == url_key(b, keep_slash=True)  # path and query; scheme ignored
