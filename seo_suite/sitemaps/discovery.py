"""Which sitemap sections the project serves: ``SEO_SUITE["SITEMAPS"]``.

::

    SEO_SUITE = {
        "SITEMAPS": {
            "pages": "myproject.sitemaps.PageSitemap",
            "articles": "blog.sitemaps.ArticleSitemap",
        },
    }

Each key is a section name (``^[a-z0-9_-]+$``, used in the URL
``/sitemap-<name>.xml`` and in file names); each value is a
``django.contrib.sitemaps.Sitemap`` subclass or its dotted path. The views in
``seo_suite.sitemaps.urls``, the ``seo_sitemap`` command and other tools of the
package read the sections through :func:`get_sitemaps`. A bad entry is logged
and skipped at runtime; check ``seo_suite.E040`` reports it.

Sections hidden by ``SEO_SUITE["SITEMAP_HIDDEN"]`` (``seo_suite.sitemaps.hidden``)
carry ``hidden=True`` in :func:`sitemap_sections` and are left out of
:func:`get_sitemaps` / :func:`get_sitemap_classes` unless ``include_hidden=True``,
so tools that list sitemaps do not print them by accident.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from django.contrib.sitemaps import Sitemap
from django.utils.module_loading import import_string

from ..conf import get_settings

logger = logging.getLogger("seo_suite")

_SECTION_NAME_RE = re.compile(r"^[a-z0-9_-]+$")

#: ``(name, repr(value))`` of bad entries already logged, so a bad entry logs once per process.
_logged: set[tuple[str, str]] = set()


@dataclass(frozen=True)
class SitemapSection:
    """One entry of ``SEO_SUITE["SITEMAPS"]``: its class, or why it cannot be used.

    ``hidden``: the section is served only at its path under
    ``SITEMAP_HIDDEN`` and left out of the public index. New fields are added
    with defaults, so code reading the record keeps working.
    """

    name: str
    sitemap_class: type[Sitemap] | None
    error: str | None = None
    hidden: bool = False


def _raw_sections() -> list[tuple[object, object]]:
    """``(name, value)`` pairs of the setting as written; ``[]`` when it is not a dict."""
    raw = get_settings().get("SITEMAPS") or {}
    if not isinstance(raw, dict):
        return []
    return list(raw.items())


def _load_section(name, value) -> type[Sitemap]:
    """The ``Sitemap`` class of one entry. Raises ``ValueError``, ``TypeError`` or ``ImportError``."""
    if not isinstance(name, str) or not _SECTION_NAME_RE.match(name):
        raise ValueError(f"section name {name!r} must match {_SECTION_NAME_RE.pattern}")
    cls = import_string(value) if isinstance(value, str) else value
    if not (isinstance(cls, type) and issubclass(cls, Sitemap)):
        raise TypeError(f"{value!r} is not a django.contrib.sitemaps.Sitemap subclass")
    return cls


def sitemap_sections() -> list[SitemapSection]:
    """Every entry of the setting, in order, with its class or the reason it is unusable."""
    from .hidden import hidden_sitemaps

    config = hidden_sitemaps()
    sections = []
    for name, value in _raw_sections():
        hidden = config.is_hidden(str(name))
        try:
            sections.append(SitemapSection(str(name), _load_section(name, value), hidden=hidden))
        except Exception as exc:  # noqa: BLE001 - one bad entry must not hide the others (E040 reports it)
            sections.append(SitemapSection(str(name), None, f"{type(exc).__name__}: {exc}", hidden=hidden))
    return sections


def get_sitemap_classes(*, include_hidden: bool = False) -> dict[str, type[Sitemap]]:
    """Section name -> ``Sitemap`` class, in the order of the setting. Bad entries are skipped and logged once.

    Hidden sections only with ``include_hidden=True``.
    """
    classes: dict[str, type[Sitemap]] = {}
    for section in sitemap_sections():
        if section.hidden and not include_hidden:
            continue
        if section.sitemap_class is not None:
            classes[section.name] = section.sitemap_class
            continue
        marker = (section.name, section.error or "")
        if marker not in _logged:
            _logged.add(marker)
            logger.error(
                "seo_suite: SEO_SUITE['SITEMAPS'][%r] is not usable (%s); section skipped", section.name, section.error
            )
    return classes


def get_sitemaps(*, include_hidden: bool = False) -> dict[str, Sitemap]:
    """Section name -> a new instance of its ``Sitemap`` class, in the order of the setting.

    A new instance per call, so callers may keep state on it. A class that
    cannot be instantiated is logged and skipped. Hidden sections only with
    ``include_hidden=True``.
    """
    sitemaps: dict[str, Sitemap] = {}
    for name, cls in get_sitemap_classes(include_hidden=include_hidden).items():
        try:
            sitemaps[name] = cls()
        except Exception:  # noqa: BLE001 - a sitemap that cannot be built must not break the others
            logger.exception("seo_suite: could not create the sitemap of section %r; section skipped", name)
    return sitemaps
