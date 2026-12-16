"""System checks for hidden sitemaps in robots.txt: ``W037`` and ``W038``.

Both IDs come from the indexing-control range (030-039), because robots.txt is
indexing control and ``W040``-``W049`` are taken. ``E047`` (a hidden sitemap in
``ROBOTS_SITEMAP_URLS``) stays in ``seo_suite/sitemaps/checks.py``.

The stored robots.txt versions are read only when the check run names
databases (``migrate``, ``check --database default``), as Django's own
database checks do; ``ROBOTS_TXT_FALLBACK`` and ``ROBOTS_SITEMAP_URLS`` are
always checked. Messages never print a hidden path.

Registered with the other checks through ``seo_suite.checks.ALL_CHECKS``; the
ID table is in that module's docstring.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlsplit

from django.core import checks

logger = logging.getLogger("seo_suite")

PUBLIC_INDEX_PATH = "/sitemap.xml"


def _raw(key: str) -> Any:
    from ..checks import _raw as raw

    return raw(key)


def _live_versions(databases) -> list[tuple[str, str]]:
    """``(label, content)`` of every active robots.txt version on ``databases``; none without databases."""
    from django.db import DatabaseError

    from ..models import RobotsTxt

    found = []
    for alias in databases or ():
        try:
            rows = list(
                RobotsTxt.objects.using(alias).filter(is_active=True).values_list("version", "site_id", "content")
            )
        except DatabaseError:  # the table does not exist yet (checks run before migrate), or the database is down
            continue
        for version, site_id, content in rows:
            scope = "every site" if site_id is None else f"site {site_id}"
            found.append((f"The live robots.txt for {scope} (v{version})", content or ""))
    return found


def _robots_texts(databases) -> list[tuple[str, str]]:
    fallback = _raw("ROBOTS_TXT_FALLBACK")
    texts = [("SEO_SUITE['ROBOTS_TXT_FALLBACK']", fallback)] if isinstance(fallback, str) else []
    return texts + _live_versions(databases)


def check_hidden_sitemap_lines(app_configs=None, databases=None, **kwargs) -> list[checks.CheckMessage]:
    """W037: the live robots.txt (or the fallback) has a line naming a hidden sitemap (any key, or a comment)."""
    from .hidden import hidden_sitemap_lines, hidden_sitemaps

    config = hidden_sitemaps()
    if not config.configured:
        return []
    messages = []
    for label, text in _robots_texts(databases):
        try:
            count = len(hidden_sitemap_lines(text, config))
        except Exception:  # noqa: BLE001 - a check must not crash the check run
            logger.exception("seo_suite: check W037 could not read %s", label)
            continue
        if count:
            messages.append(
                checks.Warning(
                    f"{label} has {count} line(s) naming a hidden sitemap. They are left out when "
                    "robots.txt is served.",
                    hint="Publish a robots.txt version without them (the admin's add form starts from the live "
                    "version with those lines removed). Submit hidden sitemaps in the search consoles only.",
                    id="seo_suite.W037",
                )
            )
    return messages


def _public_index_paths() -> set[str]:
    """The path the package's public index is mounted at; ``/sitemap.xml`` when the URLconf does not say.

    Only the package's own index answers 404 with ``public_index: False``: a project serving its own file at
    ``/sitemap.xml`` while the package's index is mounted elsewhere gets no warning for it.
    """
    from django.urls import NoReverseMatch, reverse

    try:
        return {reverse("seo_suite_sitemaps:index")}
    except NoReverseMatch:
        pass
    except Exception:  # noqa: BLE001 - a broken URLconf is reported by Django's own checks
        logger.debug("seo_suite: the URLconf could not be read for check W038", exc_info=True)
    return {PUBLIC_INDEX_PATH}


def _sitemap_urls(text: str) -> list[str]:
    from .hidden import robots_lines, sitemap_record_value

    return [value for line in robots_lines(text) if (value := sitemap_record_value(line))]


def check_robots_public_index(app_configs=None, databases=None, **kwargs) -> list[checks.CheckMessage]:
    """W038: robots.txt points at the public sitemap index while ``SITEMAP_HIDDEN['public_index']`` is off."""
    from .hidden import hidden_sitemaps

    config = hidden_sitemaps()
    if not config.configured or config.public_index:
        return []
    entries = _raw("ROBOTS_SITEMAP_URLS")
    sources = [("SEO_SUITE['ROBOTS_SITEMAP_URLS']", entries if isinstance(entries, (list, tuple)) else [])]
    sources += [(label, _sitemap_urls(text)) for label, text in _robots_texts(databases)]
    index_paths = _public_index_paths()
    return [
        checks.Warning(
            f"{label} points at the public sitemap index ({PUBLIC_INDEX_PATH} or where the include mounts it), "
            "but SITEMAP_HIDDEN['public_index'] is False, so that URL answers 404.",
            hint="Remove the Sitemap line, or set 'public_index' to True if the public sections should be listed.",
            id="seo_suite.W038",
        )
        for label, urls in sources
        if any(isinstance(url, str) and urlsplit(url).path in index_paths for url in urls)
    ]
