"""System checks for django-seo-suite configuration (``manage.py check --tag seo_suite``).

Every check reads the package settings through ``conf.get_settings()`` and never
raises: a failing import or lookup becomes a check message instead.

========================  =======  ===========================================================
ID                        Level    Condition
========================  =======  ===========================================================
``seo_suite.E001``        Error    ``RESOLVER_CLASS`` cannot be imported or is not a ``BaseResolver``
``seo_suite.E002``        Error    ``JSONLD_SERIALIZER`` / ``SITE_ID_RESOLVER`` not importable or callable
``seo_suite.E003``        Error    ``CACHE_BACKEND`` is not a ``CACHES`` alias (when a cache TTL is set)
``seo_suite.E004``        Error    an ``OBJECT_MODELS`` entry is not an installed model
``seo_suite.E005``        Error    ``contrib.seoobject`` installed without ``django.contrib.contenttypes``
``seo_suite.E006``        Error    ``DEFAULTS`` / ``SITE_DEFAULTS`` has a key that is not a ``SeoMetadata`` field
``seo_suite.W001``        Warning  no ``DjangoTemplates`` engine uses the ``seo_suite.context.seo`` processor
``seo_suite.W002``        Warning  ``OBJECT_MODELS`` is set but ``contrib.seoobject`` is not installed
``seo_suite.W003``        Warning  an ``OBJECT_MODELS`` model has a non-integer primary key
``seo_suite.W004``        Warning  ``SEO_SUITE`` has a key the package does not know
``seo_suite.W005``        Warning  a ``DEFAULT_SCHEMA_PROFILES`` key is not a registered profile
``seo_suite.W006``        Warning  a cache TTL is set but the cache backend is ``DummyCache``
``seo_suite.E030``        Error    an ``INDEXING_GUARD*`` key has the wrong type
``seo_suite.W030``        Warning  ``INDEXING_GUARD`` is ``True`` (only under ``check --deploy``)
``seo_suite.W031``        Warning  ``INDEXING_GUARD_HOSTS`` is set while the guard is off
``seo_suite.W032``        Warning  the guard is on but ``RobotsTagMiddleware`` is not in ``MIDDLEWARE``
``seo_suite.E031``        Error    a ``robots`` value in ``DEFAULTS`` / ``SITE_DEFAULTS`` is not a valid robots value
``seo_suite.W033``        Warning  a settings ``robots`` value has directives with no effect in Google, or unknown ones
``seo_suite.E045``        Error    ``HEADLESS_FIELDS`` is not ``None`` or a list of known keys, or has ``extra_head``
``seo_suite.E032``        Error    ``ROBOTS_HEADER_RULES`` / ``ROBOTS_HEADER_FROM_METADATA`` malformed
``seo_suite.W034``        Warning  a header rule matches every path (the whole site)
``seo_suite.W035``        Warning  a header rule pattern starts with ``.*`` (slow on long paths, and redundant)
``seo_suite.W036``        Warning  header settings are set but ``RobotsTagMiddleware`` is not in ``MIDDLEWARE``
``seo_suite.E033``        Error    the AI crawler data file shipped with the package cannot be loaded
``seo_suite.I030``        Info     the AI crawler data file was reviewed more than a year ago
``seo_suite.E034``        Error    a ``VERIFICATION`` entry is malformed (provider key, value, ``other`` name, shape)
``seo_suite.W037``        Warning  the live robots.txt or the fallback has a line naming a hidden sitemap
``seo_suite.W038``        Warning  robots.txt points at the public sitemap index while ``public_index`` is ``False``
``seo_suite.E010``        Error    ``PURGE_BATCH_SIZE`` / ``PURGE_SLEEP`` / ``PURGE_ADMIN_MAX_SECONDS`` out of range
``seo_suite.E011``        Error    a purge target's retention, row cap or age field is not usable
``seo_suite.W010``        Warning  a purge target has neither a retention period nor a row cap
``seo_suite.W011``        Warning  a purge target's age field has no index of its own
``seo_suite.E018``        Error    a preference's settings value is not valid (``seo_suite.preferences.checks``)
``seo_suite.W018``        Warning  a preference's settings value is not one of its code-defined choices
``seo_suite.E019``        Error    ``LOCKED_PREFERENCES`` is not a list of strings
``seo_suite.W019``        Warning  ``LOCKED_PREFERENCES`` names a key no preference is registered under
``seo_suite.E040``        Error    a ``SITEMAPS`` entry is not importable, not a ``Sitemap`` subclass, or badly named
``seo_suite.E041``        Error    ``SITEMAP_EXCLUDE`` is not a list of strings
``seo_suite.E042``        Error    ``SITEMAP_CACHE_TTL`` is not a number of 0 or more
``seo_suite.W040``        Warning  a ``SITEMAP_EXCLUDE`` entry does not start with ``/`` (it can never match)
``seo_suite.E046``        Error    ``SITEMAP_HIDDEN`` is malformed (nothing hidden is served; the sections stay hidden)
``seo_suite.E047``        Error    a ``ROBOTS_SITEMAP_URLS`` entry points at a hidden sitemap
``seo_suite.W046``        Warning  a hidden sitemap path has fewer than 16 hard-to-guess characters
``seo_suite.W047``        Warning  ``SITEMAP_HIDDEN["public_index"]`` is ``False`` while some sections are public
``seo_suite.W048``        Warning  a hidden section's file is outside the folder of the hidden index
``seo_suite.W049``        Warning  the ``SITEMAP_HIDDEN`` ``secret_path_env`` variable is not set
``seo_suite.W023``        Warning  ``NOT_FOUND_LOG`` is on but ``seo_suite.contrib.redirects`` is not installed
``seo_suite.E048``        Error    ``SITEMAP_PAGE_SIZE`` is not ``None`` or a whole number from 1 to 50,000
``seo_suite.E043``        Error    ``INDEXNOW["KEY"]`` is not 8-128 characters of ``A-Z a-z 0-9 -``
``seo_suite.E044``        Error    ``INDEXNOW`` is malformed (endpoint, key location, timeout, ...)
``seo_suite.W043``        Warning  an IndexNow key is set but no host can be built for the URLs
``seo_suite.W044``        Warning  an IndexNow key is set but the key file is not served at ``/<KEY>.txt``
``seo_suite.W041``        Warning  a ``NewsSitemap`` section has no ``publication_name`` or ``publication_date_field``
``seo_suite.W042``        Warning  a ``NewsSitemap`` window is not 0-2 days (exclusive of 0) or ``limit`` not 1-1,000
``seo_suite.W045``        Warning  a ``NewsSitemap`` ``publication_date_field`` is missing, not a date or not indexed
``seo_suite.E050``        Error    ``CHECKS`` (``seo_check``) has a value of the wrong type or an unknown URL source
``seo_suite.W050``        Warning  ``CHECKS`` has an unknown key, or ``RULES`` names no rule or a bad severity
========================  =======  ===========================================================
"""

from __future__ import annotations

from dataclasses import fields
from typing import Any

from django.core import checks
from django.utils.module_loading import import_string

TAG = "seo_suite"

_SEOOBJECT_APP = "seo_suite.contrib.seoobject"
_CONTEXT_PROCESSOR = "seo_suite.context.seo"
_DJANGO_TEMPLATES = "django.template.backends.django.DjangoTemplates"
_DUMMY_CACHE = "django.core.cache.backends.dummy.DummyCache"


def _raw(key: str) -> Any:
    """The merged setting value without importing dotted paths."""
    from .conf import get_settings

    try:
        return get_settings()._merged.get(key)
    except Exception:  # noqa: BLE001 - a malformed SEO_SUITE must not crash the check run
        return None


def _load(value: Any) -> tuple[Any, str | None]:
    """Import ``value`` when it is a dotted path; return ``(object, error)``."""
    if not isinstance(value, str):
        return value, None
    try:
        return import_string(value), None
    except Exception as exc:  # noqa: BLE001 - any import failure becomes a message
        return None, f"{type(exc).__name__}: {exc}"


def _caching_enabled() -> bool:
    for key in ("CACHE_TTL", "ROBOTS_CACHE_TTL", "SITEMAP_CACHE_TTL"):
        try:
            if (_raw(key) or 0) > 0:
                return True
        except TypeError:
            continue
    return False


def check_resolver_class(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """E001: ``RESOLVER_CLASS`` must import and subclass ``BaseResolver``."""
    from .resolver import BaseResolver

    value = _raw("RESOLVER_CLASS")
    obj, error = _load(value)
    if error is None and isinstance(obj, type) and issubclass(obj, BaseResolver):
        return []
    reason = error or "it is not a subclass of seo_suite.resolver.BaseResolver"
    return [
        checks.Error(
            f"SEO_SUITE['RESOLVER_CLASS'] = {value!r} is not usable ({reason}).",
            hint="Set it to the dotted path of a seo_suite.resolver.BaseResolver subclass.",
            id="seo_suite.E001",
        )
    ]


def check_callables(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """E002: ``JSONLD_SERIALIZER`` and ``SITE_ID_RESOLVER`` must import and be callable."""
    messages: list[checks.CheckMessage] = []
    for key in ("JSONLD_SERIALIZER", "SITE_ID_RESOLVER"):
        value = _raw(key)
        if value is None and key == "SITE_ID_RESOLVER":
            continue  # optional
        obj, error = _load(value)
        if error is None and callable(obj):
            continue
        reason = error or "it is not callable"
        messages.append(
            checks.Error(
                f"SEO_SUITE[{key!r}] = {value!r} is not usable ({reason}).",
                hint="Set it to the dotted path of a callable.",
                id="seo_suite.E002",
            )
        )
    return messages


def check_cache_backend(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """E003 / W006: the cache alias must exist and must not be a dummy cache when caching is on."""
    if not _caching_enabled():
        return []
    from django.conf import settings

    alias = _raw("CACHE_BACKEND")
    caches = getattr(settings, "CACHES", {}) or {}
    if alias not in caches:
        return [
            checks.Error(
                f"SEO_SUITE['CACHE_BACKEND'] = {alias!r} is not an alias in settings.CACHES.",
                hint=f"Use one of: {', '.join(sorted(map(str, caches))) or '(none configured)'}.",
                id="seo_suite.E003",
            )
        ]
    backend = (caches.get(alias) or {}).get("BACKEND")
    if backend == _DUMMY_CACHE:
        return [
            checks.Warning(
                f"SEO_SUITE caching is enabled but cache {alias!r} uses DummyCache.",
                hint="Caching is configured but will store nothing; point CACHE_BACKEND at a real cache "
                "or set CACHE_TTL, ROBOTS_CACHE_TTL and SITEMAP_CACHE_TTL to 0.",
                id="seo_suite.W006",
            )
        ]
    return []


def _object_model_entries() -> list:
    entries = _raw("OBJECT_MODELS") or []
    if isinstance(entries, str):
        return [entries]
    try:
        return list(entries)
    except TypeError:
        return [entries]


def check_object_models(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """E004 / W002 / W003: ``OBJECT_MODELS`` entries must be installed integer-keyed models."""
    from django.apps import apps

    entries = _object_model_entries()
    if not entries:
        return []
    messages: list[checks.CheckMessage] = []
    if not apps.is_installed(_SEOOBJECT_APP):
        messages.append(
            checks.Warning(
                "SEO_SUITE['OBJECT_MODELS'] is set but seo_suite.contrib.seoobject is not installed.",
                hint=f"Add {_SEOOBJECT_APP!r} to INSTALLED_APPS, or remove OBJECT_MODELS.",
                id="seo_suite.W002",
            )
        )

    bad: list[str] = []
    non_integer: list[str] = []
    for entry in entries:
        try:
            model = apps.get_model(entry)
        except Exception:  # noqa: BLE001 - LookupError, ValueError, TypeError ...
            bad.append(repr(entry))
            continue
        pk = model._meta.pk
        if pk is None or pk.get_internal_type() not in _INTEGER_FIELD_TYPES:
            non_integer.append(entry)
    if bad:
        messages.append(
            checks.Error(
                f"SEO_SUITE['OBJECT_MODELS'] has entries that are not installed models: {', '.join(bad)}.",
                hint="Use 'app_label.ModelName' for models of installed apps.",
                id="seo_suite.E004",
            )
        )
    if non_integer:
        messages.append(
            checks.Warning(
                f"SEO_SUITE['OBJECT_MODELS'] lists models without an integer primary key: {', '.join(non_integer)}.",
                hint="SeoObject.object_id is a positive integer, so rules cannot be attached to these models.",
                id="seo_suite.W003",
            )
        )
    return messages


_INTEGER_FIELD_TYPES = {
    "AutoField",
    "BigAutoField",
    "SmallAutoField",
    "IntegerField",
    "BigIntegerField",
    "SmallIntegerField",
    "PositiveIntegerField",
    "PositiveBigIntegerField",
    "PositiveSmallIntegerField",
}


def check_contenttypes(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """E005: ``contrib.seoobject`` needs ``django.contrib.contenttypes``."""
    from django.apps import apps

    if apps.is_installed(_SEOOBJECT_APP) and not apps.is_installed("django.contrib.contenttypes"):
        return [
            checks.Error(
                "seo_suite.contrib.seoobject requires django.contrib.contenttypes.",
                hint="Add 'django.contrib.contenttypes' to INSTALLED_APPS.",
                id="seo_suite.E005",
            )
        ]
    return []


def check_metadata_keys(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """E006: ``DEFAULTS`` and ``SITE_DEFAULTS`` values may only use ``SeoMetadata`` field names."""
    from .metadata import SeoMetadata

    known = {f.name for f in fields(SeoMetadata)}
    messages: list[checks.CheckMessage] = []

    def inspect(label: str, value: Any) -> None:
        if not isinstance(value, dict):
            return
        unknown = sorted(str(key) for key in value if key not in known)
        if unknown:
            messages.append(
                checks.Error(
                    f"{label} has keys that are not SeoMetadata fields: {', '.join(unknown)}.",
                    hint=f"Valid keys: {', '.join(sorted(known))}.",
                    id="seo_suite.E006",
                )
            )

    inspect("SEO_SUITE['DEFAULTS']", _raw("DEFAULTS"))
    site_defaults = _raw("SITE_DEFAULTS")
    if isinstance(site_defaults, dict):
        for site_id, value in site_defaults.items():
            inspect(f"SEO_SUITE['SITE_DEFAULTS'][{site_id!r}]", value)
    return messages


def check_context_processor(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """W001: a DjangoTemplates engine should use the ``seo`` context processor."""
    from django.conf import settings

    engines = [
        engine
        for engine in getattr(settings, "TEMPLATES", []) or []
        if isinstance(engine, dict) and engine.get("BACKEND") == _DJANGO_TEMPLATES
    ]
    if not engines:
        return []  # no Django template engine: nothing to wire the processor into
    for engine in engines:
        processors = (engine.get("OPTIONS") or {}).get("context_processors") or []
        if _CONTEXT_PROCESSOR in processors:
            return []
    return [
        checks.Warning(
            f"No DjangoTemplates engine lists {_CONTEXT_PROCESSOR!r} in its context processors.",
            hint="Without it, pages whose view does not use SeoViewMixin get no 'seo' template variable. "
            f"Add {_CONTEXT_PROCESSOR!r} to TEMPLATES[...]['OPTIONS']['context_processors'].",
            id="seo_suite.W001",
        )
    ]


def check_unknown_settings(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """W004: every key in ``settings.SEO_SUITE`` should be a known setting."""
    from django.conf import settings

    from .conf import DEFAULTS

    user = getattr(settings, "SEO_SUITE", None) or {}
    if not isinstance(user, dict):
        return []
    unknown = sorted(str(key) for key in user if key not in DEFAULTS)
    if not unknown:
        return []
    return [
        checks.Warning(
            f"SEO_SUITE has unknown keys: {', '.join(unknown)}.",
            hint=f"These are ignored and are likely typos. Known keys: {', '.join(sorted(DEFAULTS))}.",
            id="seo_suite.W004",
        )
    ]


def check_default_schema_profiles(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """W005: ``DEFAULT_SCHEMA_PROFILES`` keys must be registered schema profiles."""
    from .schema.registry import schema_registry

    keys = _raw("DEFAULT_SCHEMA_PROFILES") or []
    if isinstance(keys, str):
        keys = [keys]
    try:
        unknown = [key for key in keys if key not in schema_registry]
    except TypeError:
        unknown = [keys]
    if not unknown:
        return []
    return [
        checks.Warning(
            f"SEO_SUITE['DEFAULT_SCHEMA_PROFILES'] has unregistered profile keys: "
            f"{', '.join(map(repr, unknown))}.",
            hint=f"Registered keys: {', '.join(schema_registry.keys())}.",
            id="seo_suite.W005",
        )
    ]


# --- headless data (E045) --------------------------------------------------------------


def check_headless_fields(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """E045: ``HEADLESS_FIELDS`` must be ``None`` or a list/tuple of known keys; never ``extra_head``."""
    from .headless import _NEVER_EXPOSED, FIELDS

    value = _raw("HEADLESS_FIELDS")
    if value is None:
        return []
    hint = f"Use None (the default keys) or a list of: {', '.join(FIELDS)}."
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        return [
            checks.Error(
                f"SEO_SUITE['HEADLESS_FIELDS'] = {value!r} is not a list; the default keys are served instead.",
                hint=hint,
                id="seo_suite.E045",
            )
        ]
    bad = [name for name in value if name != "version" and (name not in FIELDS or name in _NEVER_EXPOSED)]
    if not bad:
        return []
    return [
        checks.Error(
            f"SEO_SUITE['HEADLESS_FIELDS'] names keys that are unknown or never exposed: "
            f"{', '.join(map(repr, bad))}. They are left out.",
            hint=hint + " extra_head holds HTML and is never exposed.",
            id="seo_suite.E045",
        )
    ]


# --- indexing control (E030-E034, W030-W036, I030): seo_suite/indexing_checks.py ---
from .indexing_checks import (  # noqa: E402
    check_ai_crawler_data,
    check_indexing_guard_config,
    check_indexing_guard_deploy,
    check_indexing_guard_types,
    check_robots_header_config,
    check_robots_header_settings,
    check_robots_values,
    check_verification,
)

# --- purging tables that grow (E010, E011, W010, W011): seo_suite/maintenance_checks.py ---
from .maintenance_checks import check_purge_settings, check_purge_targets  # noqa: E402

# --- sitemaps (E040, E041, E042, E048, W040): seo_suite/sitemaps/checks.py ---
# isort: split
from .sitemaps.checks import check_sitemap_settings, check_sitemaps  # noqa: E402

# --- hidden sitemaps (E046, E047, W046, W047, W048, W049): seo_suite/sitemaps/checks.py ---
# isort: split
from .sitemaps.checks import check_hidden_robots, check_hidden_sitemaps  # noqa: E402

# --- hidden sitemaps in robots.txt (W037, W038): seo_suite/sitemaps/robots_checks.py ---
# isort: split
from .sitemaps.robots_checks import check_hidden_sitemap_lines, check_robots_public_index  # noqa: E402

# --- news sitemaps (W041, W042, W045): seo_suite/sitemaps/checks.py ---
# isort: split
from .sitemaps.checks import check_news_sitemaps  # noqa: E402

# --- IndexNow (E043, E044, W043, W044): seo_suite/indexnow/checks.py ---
# isort: split
from .indexnow.checks import check_indexnow_config, check_indexnow_settings  # noqa: E402

# --- seo_check (E050, W050): seo_suite/checking/checks.py ---
# isort: split
from .checking.checks import check_seo_check_settings  # noqa: E402

ALL_CHECKS = (
    check_resolver_class,
    check_callables,
    check_cache_backend,
    check_object_models,
    check_contenttypes,
    check_metadata_keys,
    check_context_processor,
    check_unknown_settings,
    check_default_schema_profiles,
    check_indexing_guard_types,
    check_indexing_guard_config,
    check_robots_values,
    check_headless_fields,
    # X-Robots-Tag header
    check_robots_header_settings,
    check_robots_header_config,
    # AI crawler presets
    check_ai_crawler_data,
    # site-verification meta tags
    check_verification,
    # purging tables that grow
    check_purge_settings,
    check_purge_targets,
    # sitemaps
    check_sitemaps,
    check_sitemap_settings,
    # hidden sitemaps
    check_hidden_sitemaps,
    check_hidden_robots,
    check_hidden_sitemap_lines,
    check_robots_public_index,
    # IndexNow
    check_indexnow_settings,
    check_indexnow_config,
    # news sitemaps
    check_news_sitemaps,
    # seo_check
    check_seo_check_settings,
)


# --- 404 log (its other checks live in seo_suite.contrib.redirects.checks) ---
def check_not_found_log_app(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """W023: the 404 log is switched on but the app that holds it is missing, so nothing is logged."""
    from django.apps import apps

    if _raw("NOT_FOUND_LOG") is not True or apps.is_installed("seo_suite.contrib.redirects"):
        return []
    return [
        checks.Warning(
            "SEO_SUITE['NOT_FOUND_LOG'] is on, but seo_suite.contrib.redirects is not installed, so no 404 is logged.",
            hint="Add 'seo_suite.contrib.redirects' to INSTALLED_APPS and its middleware to MIDDLEWARE, then migrate.",
            id="seo_suite.W023",
        )
    ]


ALL_CHECKS += (check_not_found_log_app,)

#: Checks that run only under ``manage.py check --deploy``.
DEPLOY_CHECKS = (check_indexing_guard_deploy,)


def register_checks() -> None:
    """Register every check under the ``seo_suite`` tag (called from ``AppConfig.ready``)."""
    for check in ALL_CHECKS:
        checks.register(check, TAG)
    for check in DEPLOY_CHECKS:
        checks.register(check, TAG, deploy=True)
