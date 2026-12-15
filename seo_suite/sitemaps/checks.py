"""System checks for sitemaps: ``E040``, ``E041``, ``E042``, ``W040``.

Registered with the other checks through ``seo_suite.checks.ALL_CHECKS``; the
ID table is in that module's docstring.
"""

from __future__ import annotations

from typing import Any

from django.core import checks


def _raw(key: str) -> Any:
    from ..checks import _raw as raw

    return raw(key)


def check_sitemaps(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """E040: every ``SITEMAPS`` entry must be a well-named ``Sitemap`` subclass (bad ones are skipped at runtime)."""
    from .discovery import sitemap_sections

    raw = _raw("SITEMAPS")
    if raw in (None, {}):
        return []
    if not isinstance(raw, dict):
        return [
            checks.Error(
                f"SEO_SUITE['SITEMAPS'] must be a dict of section name to Sitemap class, not {type(raw).__name__}.",
                hint='For example {"pages": "myproject.sitemaps.PageSitemap"}.',
                id="seo_suite.E040",
            )
        ]
    return [
        checks.Error(
            f"SEO_SUITE['SITEMAPS'][{section.name!r}] is not usable ({section.error}).",
            hint="Use a name of lower-case letters, digits, '-' and '_', and the dotted path of a "
            "django.contrib.sitemaps.Sitemap subclass.",
            id="seo_suite.E040",
        )
        for section in sitemap_sections()
        if section.error is not None
    ]


def _bad_sitemap_settings() -> list[tuple[str, str]]:
    problems = []
    exclude = _raw("SITEMAP_EXCLUDE")
    if exclude is not None and not (
        isinstance(exclude, (list, tuple)) and all(isinstance(entry, str) for entry in exclude)
    ):
        problems.append(("seo_suite.E041", f"SEO_SUITE['SITEMAP_EXCLUDE'] = {exclude!r} must be a list of paths"))
    ttl = _raw("SITEMAP_CACHE_TTL")
    if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or ttl < 0:
        problems.append(("seo_suite.E042", f"SEO_SUITE['SITEMAP_CACHE_TTL'] = {ttl!r} must be seconds, 0 or more"))
    return problems


def check_sitemap_settings(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """E041 / E042 / W040: ``SITEMAP_EXCLUDE`` and ``SITEMAP_CACHE_TTL`` types; exclusion entries that cannot match."""
    messages: list[checks.CheckMessage] = [
        checks.Error(problem + ".", hint="A wrong value is ignored at runtime.", id=check_id)
        for check_id, problem in _bad_sitemap_settings()
    ]
    exclude = _raw("SITEMAP_EXCLUDE")
    if isinstance(exclude, (list, tuple)):
        for entry in exclude:
            if isinstance(entry, str) and not entry.startswith("/"):
                messages.append(
                    checks.Warning(
                        f"SEO_SUITE['SITEMAP_EXCLUDE'] entry {entry!r} does not start with '/'.",
                        hint="Entries are matched against get_absolute_url(), which starts with '/'; "
                        'write "/search/" or "/tag/*".',
                        id="seo_suite.W040",
                    )
                )
    return messages
