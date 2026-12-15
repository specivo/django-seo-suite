"""Which URLs IndexNow may submit: exactly what the public sitemap lists, on the site's own host.

* Sections come from :func:`~seo_suite.sitemaps.get_sitemaps` (public sections
  only): a hidden section and its items are never submitted, nor any URL under
  the hidden folder or equal to a mounted hidden path.
* Items go through the sitemap's own page pipeline (``include_item``,
  ``SITEMAP_EXCLUDE``, noindex, cross-host canonical), so drafts and noindex
  pages never leave the site.
* While the indexing guard (F38) covers a host, nothing for that host is built.
* A URL whose host is not the batch host, or outside the key file's folder, is dropped.
"""

from __future__ import annotations

import logging
import posixpath
import types
from collections.abc import Iterable
from typing import Any
from urllib.parse import unquote, urlsplit

from django.contrib.sitemaps import Sitemap
from django.db.models import QuerySet

from ..conf import get_settings
from ..guard import indexing_blocked
from .client import MAX_URLS_PER_REQUEST
from .config import IndexNowConfig, indexnow_config

logger = logging.getLogger("seo_suite")

#: Primary keys per ``items().filter(pk__in=...)`` query (SQLite and Oracle parameter limits).
PK_CHUNK = 500


# -- hosts -------------------------------------------------------------------------
def default_site(site_id: Any = None):
    """The site URLs are built for: ``CANONICAL_DOMAIN``, else a ``Site`` (``site_id`` or the current one).

    ``None`` when neither is available (check ``seo_suite.W043``).
    """
    domain = get_settings()["CANONICAL_DOMAIN"]
    if domain:
        return types.SimpleNamespace(domain=str(domain), name=str(domain), id=site_id)
    from django.apps import apps

    if not apps.is_installed("django.contrib.sites"):
        return None
    from django.contrib.sites.models import Site

    try:
        if site_id is not None:
            site = Site.objects.filter(pk=site_id).first()
            if site is not None:
                return site
        return Site.objects.get_current()
    except Exception:  # noqa: BLE001 - no current site (SITE_ID unset): no host
        logger.warning("seo_suite: IndexNow cannot find the current Site; nothing is built")
        return None


def own_hosts() -> set[str]:
    """Hosts the site may submit for, lower-cased: ``CANONICAL_DOMAIN`` when set, else every ``Site`` domain."""
    domain = get_settings()["CANONICAL_DOMAIN"]
    if domain:
        return {str(domain).lower()}
    from django.apps import apps

    if not apps.is_installed("django.contrib.sites"):
        return set()
    from django.contrib.sites.models import Site

    return {domain.lower() for domain in Site.objects.values_list("domain", flat=True)[:1000]}


# -- the key file ----------------------------------------------------------------------
def key_file_path(config: IndexNowConfig | None = None) -> str | None:
    """Path of the key file: ``KEY_LOCATION``, else the key view's path; ``None`` if it is not routed."""
    config = config if config is not None else indexnow_config()
    if not config.enabled:
        return None
    if config.key_location:
        return config.key_location
    from django.urls import NoReverseMatch, reverse

    try:
        return reverse("seo_suite:indexnow_key", kwargs={"key": config.key})
    except NoReverseMatch:
        return None


def key_location_for(scheme: str, host: str, config: IndexNowConfig | None = None) -> str | None:
    """The ``keyLocation`` to send: ``None`` when the key file is ``/<key>.txt`` (the protocol's default)."""
    config = config if config is not None else indexnow_config()
    path = key_file_path(config)
    if path is None or path == f"/{config.key}.txt":
        return None
    return f"{scheme}://{host}{path}"


def key_scope(config: IndexNowConfig | None = None) -> str:
    """The folder whose URLs the key may submit: ``/`` for a root key file, else the key file's folder."""
    path = key_file_path(config)
    if not path:
        return "/"
    folder = posixpath.dirname(path)
    return folder.rstrip("/") + "/"


# -- filtering -----------------------------------------------------------------------------
def _hidden_config():
    from ..sitemaps.hidden import hidden_sitemaps

    return hidden_sitemaps()


def is_submittable(url: str, host: str, *, scope: str = "/", hidden=None) -> bool:
    """Whether ``url`` may go in a batch for ``host``: same host, http(s), inside the key scope, not hidden."""
    from ..sitemaps.hidden import mentions_hidden

    if not isinstance(url, str) or len(url) > 2048:
        return False
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or parts.netloc.lower() != host.lower():
        return False
    if not (parts.path or "/").startswith(scope):
        return False
    hidden = hidden if hidden is not None else _hidden_config()
    # The decoded path too (``/%73ecret/``), and the whole URL (a hidden path in the query).
    return not any(mentions_hidden(text, hidden) for text in (unquote(parts.path or "/"), url))


def group_by_host(urls: Iterable[str]) -> dict[str, list[str]]:
    """URLs by their host (as written), in order, each URL once."""
    groups: dict[str, list[str]] = {}
    seen: set[str] = set()
    for url in urls:
        if url in seen:
            continue
        seen.add(url)
        groups.setdefault(urlsplit(url).netloc, []).append(url)
    return groups


def chunks(values: list, size: int = MAX_URLS_PER_REQUEST):
    for start in range(0, len(values), size):
        yield values[start : start + size]


# -- sections and items --------------------------------------------------------------------
def public_sections() -> dict[str, Sitemap]:
    """The public sections (``get_sitemaps()``); hidden sections are never part of IndexNow."""
    from ..sitemaps import get_sitemaps

    return get_sitemaps()


def pk_key(model, pk) -> str | None:
    """``pk`` as the string queue rows store: normalised by the model's pk field; ``None`` if invalid."""
    try:
        value = model._meta.pk.to_python(pk)
    except Exception:  # noqa: BLE001 - ValidationError, a composite key, ...
        return None
    return None if value is None else str(value)


def items_by_pk(sitemap: Sitemap, pks: list, *, using: str | None = None) -> list:
    """The members of ``sitemap.items()`` whose primary key is in ``pks`` (others are not listed).

    Raises what ``items()`` or the query raises: the caller decides what a broken
    section means (the queue backs its rows off; a delete queues nothing).
    """
    items = sitemap.items()
    if isinstance(items, QuerySet) and not items.query.is_sliced and not items.query.combinator:
        if using is not None:
            items = items.using(using)
        keys = [key for key in (pk_key(items.model, pk) for pk in pks) if key is not None]
        found = []
        for start in range(0, len(keys), PK_CHUNK):
            found.extend(items.filter(pk__in=keys[start : start + PK_CHUNK]))
        return found
    wanted = {str(pk) for pk in pks}
    return [item for item in items if str(getattr(item, "pk", None)) in wanted]


def listed_urls(sitemap: Sitemap, items: list, site) -> list[tuple[Any, str]]:
    """``(item, absolute URL)`` the sitemap would list for ``items``; ``[]`` under the indexing guard."""
    from ..sitemaps.base import SeoSitemap

    if not items:
        return []
    try:
        if isinstance(sitemap, SeoSitemap):
            return sitemap._seo_listed_locations(items, site) or []
        return _plain_locations(sitemap, items, site)
    except Exception:  # noqa: BLE001 - a broken section must not stop the others
        logger.exception("seo_suite: IndexNow: could not build the URLs of sitemap %s", type(sitemap).__name__)
        return []


def _plain_locations(sitemap: Sitemap, items: list, site) -> list[tuple[Any, str]]:
    """A plain Django ``Sitemap``: its ``location`` per item (and language), no other rule."""
    domain = sitemap.get_domain(site)
    if indexing_blocked(host=domain):
        return []
    scheme = sitemap.get_protocol("https")  # Django 4.2 would default to http (and warn)
    pairs = []
    for item in items:
        keys = [(item, lang) for lang in sitemap.get_languages_for_item(item)] if sitemap.i18n else [item]
        pairs.extend((item, f"{scheme}://{domain}{sitemap._location(key)}") for key in keys)
    return pairs
