"""Settings access for django-seo-suite.

Everything is configured through a single ``SEO_SUITE`` dict in the project's
settings module. This module merges that dict over the package defaults and
exposes typed accessors plus an ``import_from_string`` helper for the swappable
class settings (``RESOLVER_CLASS``, ``JSONLD_SERIALIZER`` ...).

The merged settings are cached and rebuilt automatically when Django emits the
``setting_changed`` signal (so ``override_settings`` works in tests).
"""

from __future__ import annotations

import copy
from importlib import import_module
from typing import Any

from django.core.signals import setting_changed
from django.dispatch import receiver
from django.utils.functional import cached_property
from django.utils.module_loading import import_string

# Keys whose dict values are deep-merged with the project's values rather than
# replaced wholesale.
_DEEP_MERGE_KEYS = {"DEFAULTS", "SITE_DEFAULTS", "CHECKS"}

DEFAULTS: dict[str, Any] = {
    # --- resolution ---
    "RESOLVER_CLASS": "seo_suite.resolver.Resolver",
    "SITE_ID_RESOLVER": None,
    # --- default (lowest precedence) metadata seed ---
    "DEFAULTS": {
        "title_suffix": "",
        "robots": "index,follow",  # a string (written as is), a dict or a RobotsDirectives
        "og": {"type": "website"},
        "twitter": {},
    },
    "SITE_DEFAULTS": {},  # {site_id | None: {...partial metadata...}}
    # --- canonical / i18n ---
    "CANONICAL_DOMAIN": None,
    "FORCE_HTTPS_CANONICAL": True,
    "LIST_CANONICAL_INCLUDES_PAGE": True,
    "HREFLANG_X_DEFAULT": True,
    # --- caching ---
    "CACHE_TTL": 0,  # seconds; 0 disables caching entirely
    "CACHE_BACKEND": "default",
    "CACHE_KEY_PREFIX": "seosuite:v1",
    # --- robots.txt ---
    "ROBOTS_TXT_FALLBACK": "User-agent: *\nAllow: /",  # served when no active version exists
    "ROBOTS_SITEMAP_URLS": [],  # URLs appended to the output as "Sitemap:" lines
    "ROBOTS_CACHE_TTL": 0,  # seconds; 0 disables robots.txt caching
    # --- optional providers ---
    "OBJECT_MODELS": [],  # allowlist of "app_label.Model" for the seoobject provider
    # --- schema ---
    "DEFAULT_SCHEMA_PROFILES": [],
    "JSONLD_SERIALIZER": "seo_suite.schema.default_serializer",
    # --- admin ---
    "ADMIN_GROUP_APPS": True,  # merge seo_suite* apps into one admin index section
    # --- non-production indexing guard (see seo_suite/guard.py) ---
    "INDEXING_GUARD": False,  # True: noindex every page, header and robots.txt in this process
    "INDEXING_GUARD_HOSTS": [],  # non-production hosts (ALLOWED_HOSTS syntax); empty = every host
    "INDEXING_GUARD_ROBOTS_TXT": True,  # serve "Disallow: /" while the guard is active
    # --- headless data (see seo_suite/headless.py) ---
    "HEADLESS_FIELDS": None,  # keys of to_data() / SeoMetadataView; None = headless.DEFAULT_FIELDS
    # --- X-Robots-Tag header (see seo_suite/middleware.py) ---
    "ROBOTS_HEADER_RULES": [],  # [{"pattern": r"^/downloads/", "robots": "noindex", "content_types": [...]}]
    "ROBOTS_HEADER_FROM_METADATA": False,  # True: HTML pages also send their resolved robots as a header
    # --- redirects (seo_suite.contrib.redirects) ---
    "REDIRECTS_REGEX": False,  # try enabled regex rules after exact rules; off: regex rows are ignored
    "REDIRECTS_TRACK_HITS": False,  # approximate hit counts, at most one write per rule per process a minute
    "REDIRECTS_IMPORT_STORAGE": None,  # STORAGES alias for uploaded import files; None: default_storage
    # --- site-verification meta tags (see seo_suite/verification.py) ---
    "VERIFICATION": {},  # {site_id | None: {"google": "token" | [...], ..., "other": [(name, value)]}}
    # --- purging tables that grow (seo_purge, maintenance.delete_in_batches) ---
    "PURGE_BATCH_SIZE": None,  # primary-key values per batch; None: 1,000 (500 on SQLite)
    "PURGE_SLEEP": None,  # seconds between batches; None: 0.05 (0.1 on SQLite)
    "PURGE_ADMIN_MAX_SECONDS": 5,  # how long one click of an admin purge action deletes
    # --- sitemaps (see seo_suite/sitemaps/) ---
    "SITEMAPS": {},  # {"section": "app.sitemaps.SectionSitemap"}; served by seo_suite.sitemaps.urls
    "SITEMAP_EXCLUDE": [],  # path prefixes ("/search/") and globs ("/tag/*") left out of every SeoSitemap
    "SITEMAP_CACHE_TTL": 0,  # seconds a rendered sitemap page is cached; 0 = render on every request
    # --- hidden sitemaps (see seo_suite/sitemaps/hidden.py) ---
    "SITEMAP_HIDDEN": {},  # {"secret_path": "<secret>", "sections": [...], ...}; {} = every section is public
    # --- 404 log (seo_suite.contrib.redirects, see contrib/redirects/notfound.py) ---
    "NOT_FOUND_LOG": False,  # True: count real 404s no redirect rule handled, one row per site and path
    "NOT_FOUND_LOG_RETENTION_DAYS": 90,  # rows not seen for this many days are purged; 0 keeps them for ever
    "NOT_FOUND_LOG_MAX_ROWS": 50_000,  # soft cap: new paths are dropped above it, known ones still count; 0 = none
    "NOT_FOUND_LOG_IGNORE": None,  # regexes of paths not to log; None = DEFAULT_NOT_FOUND_IGNORE, [] = log all
    "NOT_FOUND_LOG_PRUNE_IN_REQUEST": True,  # prune <= 500 old or over-cap rows at most once an hour per process
    # --- upgrade safety: output 0.4.0 did not produce is opt-in ---
    "ROBOTS_NORMALISE": False,  # True: robots strings are written normalised ("index,follow" -> "index, follow")
    "SITEMAP_PAGE_SIZE": None,  # URLs per SeoSitemap page; None: Django's 50,000 (10,000 suits shared hosts)
    # --- IndexNow (see seo_suite/indexnow/) ---
    "INDEXNOW": {},  # {"KEY": "<8-128 of A-Za-z0-9->", "ENDPOINT": "indexnow", ...}; {} or no KEY = off
    # --- admin preferences (see seo_suite/preferences/): saved values override these settings ---
    "LOCKED_PREFERENCES": [],  # preference keys fixed by settings and read-only in the admin; ["*"] = all
    "NEWS_TITLE_SOURCE": "title",  # <news:title>: "title" (no site suffix), "full_title", "str" or "field"
    "NEWS_TITLE_FIELD": "",  # attribute of the item read when NEWS_TITLE_SOURCE is "field"
    # --- seo_check (see seo_suite/checking/); read only by the command ---
    "CHECKS": {
        "URL_SOURCES": ["sitemaps", "seopath"],  # "objects" too, or dotted paths of callables yielding paths
        "RULES": {},  # {"rule.id" or "prefix": "error" | "warning" | "info" | "off"}
        "TITLE_LENGTH": (10, 60),  # characters, inclusive; outside: title.length (info)
        "DESCRIPTION_LENGTH": (50, 160),  # characters, inclusive; outside: description.length (info)
        "MAX_PAGE_BYTES": 5_000_000,  # larger bodies are not parsed (response.too_large)
        # --- link checker (seo_check --links --external) ---
        "EXTERNAL_HOSTS": None,  # None: any public host; or ["example.org", ".example.net" (+ subdomains)]
        "USER_AGENT": None,  # None: "django-seo-suite-linkcheck/<version> (+https://pypi.org/project/django-seo-suite/)"
    },
}

# Paths the 404 log skips by default: scanner probes for software the site does
# not run. Extend it in settings: ``DEFAULT_NOT_FOUND_IGNORE + [r"^/reset/"]``.
# Matched with ``re.search`` against the normalised, percent-encoded path.
DEFAULT_NOT_FOUND_IGNORE: list[str] = [
    r"(?i)\.(?:php\d?|aspx?|jsp|cgi|env|ini|sql|bak|swp)(?:/|$)",
    r"(?i)^/(?:wp-|wordpress|\.git|cgi-bin|phpmyadmin|xmlrpc)",
    r"/\.",
]

# Settings expressed as dotted import strings, resolved lazily to objects.
_IMPORT_STRINGS = {"RESOLVER_CLASS", "JSONLD_SERIALIZER", "SITE_ID_RESOLVER"}


def import_from_string(value: Any, setting_name: str = "") -> Any:
    """Resolve a dotted path to the referenced object; pass through non-strings."""
    if value is None or not isinstance(value, str):
        return value
    try:
        return import_string(value)
    except ImportError as exc:  # pragma: no cover - defensive
        raise ImportError(f"Could not import '{value}' for SEO_SUITE setting '{setting_name}': {exc}") from exc


def _deep_merge(base: dict, override: dict) -> dict:
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


class SeoSuiteSettings:
    """Lazy, cached view over ``settings.SEO_SUITE`` merged with the defaults."""

    @cached_property
    def _merged(self) -> dict[str, Any]:
        from django.conf import settings as django_settings

        user = getattr(django_settings, "SEO_SUITE", {}) or {}
        merged = copy.deepcopy(DEFAULTS)
        for key, value in user.items():
            if key in _DEEP_MERGE_KEYS and isinstance(value, dict) and isinstance(merged.get(key), dict):
                merged[key] = _deep_merge(merged[key], value)
            else:
                merged[key] = copy.deepcopy(value)
        return merged

    def __getitem__(self, key: str) -> Any:
        value = self._merged[key]
        if key in _IMPORT_STRINGS:
            value = import_from_string(value, key)
        return value

    def get(self, key: str, default: Any = None) -> Any:
        if key not in self._merged:
            return default
        return self[key]

    def reload(self) -> None:
        self.__dict__.pop("_merged", None)


settings = SeoSuiteSettings()


def get_settings() -> SeoSuiteSettings:
    return settings


@receiver(setting_changed)
def _reload_on_change(*, setting=None, **kwargs):  # pragma: no cover - exercised indirectly
    if setting == "SEO_SUITE":
        settings.reload()


def import_module_safe(dotted_path: str):  # pragma: no cover - thin wrapper
    return import_module(dotted_path)
