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
``seo_suite.E010``        Error    ``PURGE_BATCH_SIZE`` / ``PURGE_SLEEP`` / ``PURGE_ADMIN_MAX_SECONDS`` out of range
``seo_suite.E011``        Error    a purge target's retention, row cap or age field is not usable
``seo_suite.W010``        Warning  a purge target has neither a retention period nor a row cap
``seo_suite.W011``        Warning  a purge target's age field has no index of its own
========================  =======  ===========================================================
"""

from __future__ import annotations

import re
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
    for key in ("CACHE_TTL", "ROBOTS_CACHE_TTL"):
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
                "or set CACHE_TTL and ROBOTS_CACHE_TTL to 0.",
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


# --- non-production indexing guard (E030, W030-W032) -------------------------------

_GUARD_BOOL_KEYS = ("INDEXING_GUARD", "INDEXING_GUARD_ROBOTS_TXT")
_ROBOTS_TAG_MIDDLEWARE = "seo_suite.middleware.RobotsTagMiddleware"


def _is_host_list(value: Any) -> bool:
    return isinstance(value, (list, tuple, set, frozenset)) and all(isinstance(entry, str) and entry for entry in value)


def check_indexing_guard_types(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """E030: the guard keys must have the right type (a wrong value fails silently)."""
    messages: list[checks.CheckMessage] = []
    for key in _GUARD_BOOL_KEYS:
        value = _raw(key)
        if not isinstance(value, bool):
            messages.append(
                checks.Error(
                    f"SEO_SUITE[{key!r}] = {value!r} is not a bool.",
                    hint="Use True or False. Only the value True switches the indexing guard on; "
                    "convert environment variables explicitly, e.g. os.environ.get('X') == '1'.",
                    id="seo_suite.E030",
                )
            )
    hosts = _raw("INDEXING_GUARD_HOSTS")
    if not _is_host_list(hosts):
        messages.append(
            checks.Error(
                f"SEO_SUITE['INDEXING_GUARD_HOSTS'] = {hosts!r} is not a list of host names.",
                hint="Use a list of non-empty strings in ALLOWED_HOSTS syntax, e.g. ['staging.example.com'].",
                id="seo_suite.E030",
            )
        )
    return messages


def _has_robots_tag_middleware() -> bool:
    from django.conf import settings

    from .middleware import RobotsTagMiddleware

    for entry in getattr(settings, "MIDDLEWARE", None) or []:
        if entry == _ROBOTS_TAG_MIDDLEWARE:
            return True
        obj, _error = _load(entry)
        if isinstance(obj, type) and issubclass(obj, RobotsTagMiddleware):
            return True
    return False


def check_indexing_guard_config(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """W031 / W032: a host list with the guard off; the guard on without the middleware."""
    enabled = _raw("INDEXING_GUARD") is True
    if not enabled:
        if _raw("INDEXING_GUARD_HOSTS"):
            return [
                checks.Warning(
                    "SEO_SUITE['INDEXING_GUARD_HOSTS'] is set but INDEXING_GUARD is not True, so it has no effect.",
                    hint="Set INDEXING_GUARD = True on the deployments that should not be indexed.",
                    id="seo_suite.W031",
                )
            ]
        return []
    if _has_robots_tag_middleware():
        return []
    return [
        checks.Warning(
            "The indexing guard is on but RobotsTagMiddleware is not in MIDDLEWARE.",
            hint=f"Add {_ROBOTS_TAG_MIDDLEWARE!r} to MIDDLEWARE so that non-HTML responses "
            "(files, JSON, PDFs) also carry X-Robots-Tag: noindex, nofollow.",
            id="seo_suite.W032",
        )
    ]


def check_indexing_guard_deploy(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """W030 (``check --deploy`` only): the guard is on for every host.

    In host mode (a non-empty ``INDEXING_GUARD_HOSTS``) the guard is meant to be on
    in the production process too, and unlisted hosts are never blocked, so a
    warning there would only teach people to silence it.
    """
    from .guard import guards_every_host

    if not guards_every_host():
        return []
    return [
        checks.Warning(
            "SEO_SUITE['INDEXING_GUARD'] is True: if this is production, search engines are being told "
            "not to index it.",
            hint="Switch the guard on only in staging and test settings.",
            id="seo_suite.W030",
        )
    ]


# --- structured robots directives (E031, W033) -------------------------------------


def _settings_robots_values() -> list[tuple[str, Any]]:
    """``(label, value)`` for every ``robots`` key in ``DEFAULTS`` and ``SITE_DEFAULTS``."""
    found: list[tuple[str, Any]] = []
    defaults = _raw("DEFAULTS")
    if isinstance(defaults, dict) and "robots" in defaults:
        found.append(("SEO_SUITE['DEFAULTS']['robots']", defaults["robots"]))
    site_defaults = _raw("SITE_DEFAULTS")
    if isinstance(site_defaults, dict):
        for site_id, layer in site_defaults.items():
            if isinstance(layer, dict) and "robots" in layer:
                found.append((f"SEO_SUITE['SITE_DEFAULTS'][{site_id!r}]['robots']", layer["robots"]))
    return found


def _robots_messages(label: str, value: Any) -> list[checks.CheckMessage]:
    from django.core.exceptions import ValidationError

    from .robots import RobotsDirectives

    if value is None or value == "":
        return []  # an explicit empty: no robots meta
    try:
        directives = RobotsDirectives.from_value(value)
        directives.validate()
    except (TypeError, ValueError, ValidationError) as exc:
        reason = "; ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
        return [
            checks.Error(
                f"{label} = {value!r} is not a valid robots value ({reason}).",
                hint="Use a string such as 'noindex, nofollow', a dict such as {'index': False}, "
                "or a seo_suite.robots.RobotsDirectives.",
                id="seo_suite.E031",
            )
        ]
    odd = [*directives.ineffective, *directives.unknown]
    if not odd:
        return []
    return [
        checks.Warning(
            f"{label} has robots directives that Google ignores or that no major search engine documents: "
            f"{', '.join(odd)}.",
            hint="noarchive and nocache are still read by Bing; noodp, noydir and nositelinkssearchbox are retired. "
            "Remove the others, or silence seo_suite.W033 if you need them for another crawler.",
            id="seo_suite.W033",
        )
    ]


def check_robots_values(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """E031 / W033: ``robots`` values in the settings must parse; flag ineffective and unknown tokens."""
    messages: list[checks.CheckMessage] = []
    for label, value in _settings_robots_values():
        messages.extend(_robots_messages(label, value))
    return messages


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
# --- X-Robots-Tag header (E032, W034) ---------------------------------------------


def check_robots_header_settings(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """E032: ``ROBOTS_HEADER_RULES`` and ``ROBOTS_HEADER_FROM_METADATA`` must be usable.

    A bad rule is skipped at run time (logged), so it would otherwise fail silently.
    """
    from .robots_header import rule_errors

    hint = (
        "Each rule is a dict: {'pattern': r'^/downloads/', 'robots': 'noindex', "
        "'content_types': ['application/pdf']} (content_types is optional)."
    )
    messages: list[checks.CheckMessage] = []
    from_metadata = _raw("ROBOTS_HEADER_FROM_METADATA")
    if not isinstance(from_metadata, bool):
        messages.append(
            checks.Error(
                f"SEO_SUITE['ROBOTS_HEADER_FROM_METADATA'] = {from_metadata!r} is not a bool.",
                hint="Use True or False; only True turns the header on for HTML pages.",
                id="seo_suite.E032",
            )
        )
    rules = _raw("ROBOTS_HEADER_RULES")
    if not isinstance(rules, (list, tuple)):
        messages.append(
            checks.Error(
                f"SEO_SUITE['ROBOTS_HEADER_RULES'] = {rules!r} is not a list of rules.", hint=hint, id="seo_suite.E032"
            )
        )
        return messages
    for position, rule in enumerate(rules):
        errors = rule_errors(rule)
        if errors:
            messages.append(
                checks.Error(
                    f"SEO_SUITE['ROBOTS_HEADER_RULES'][{position}] is skipped: {'; '.join(errors)}.",
                    hint=hint,
                    id="seo_suite.E032",
                )
            )
    return messages


def _site_wide_rule(rule: Any) -> bool:
    """A usable rule whose pattern matches ``/`` and an arbitrary path, not narrowed away from HTML."""
    from .robots_header import rule_errors

    if rule_errors(rule) or not all(re.search(rule["pattern"], probe) for probe in _SITE_WIDE_PROBES):
        return False
    types = {entry.strip().lower() for entry in rule.get("content_types") or ()}
    return not types or bool(types & {"text/html", "text/*"})


_LEADING_ANY = re.compile(r"^\^?\(?(\?:)?\.\*")
# Paths a site-wide pattern matches: the home page and one nobody would target.
_SITE_WIDE_PROBES = ("/", "/seo-suite-probe/x.y")


def check_robots_header_config(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """W034 / W035 / W036: a rule covering the whole site, a leading ``.*``; settings without the middleware."""
    from .robots_header import rule_errors

    rules = _raw("ROBOTS_HEADER_RULES")
    rules = list(rules) if isinstance(rules, (list, tuple)) else []
    messages = [
        checks.Warning(
            f"SEO_SUITE['ROBOTS_HEADER_RULES'][{position}] (pattern {rule['pattern']!r}) matches every path, "
            "so it sends its X-Robots-Tag on every page of the site.",
            hint="Anchor the pattern to the paths it is for, e.g. r'^/downloads/'. To keep a whole "
            "non-production site out of search results use INDEXING_GUARD instead.",
            id="seo_suite.W034",
        )
        for position, rule in enumerate(rules)
        if _site_wide_rule(rule)
    ]
    messages.extend(
        checks.Warning(
            f"SEO_SUITE['ROBOTS_HEADER_RULES'][{position}] (pattern {rule['pattern']!r}) starts with '.*'. "
            "Patterns are searched anywhere in the path, so it adds nothing, and its cost grows with the "
            "square of the path length, which visitors choose.",
            hint="Drop the leading '.*' (and the '^' before it), or anchor the pattern to a prefix "
            "such as r'^/downloads/'.",
            id="seo_suite.W035",
        )
        for position, rule in enumerate(rules)
        if not rule_errors(rule) and _LEADING_ANY.match(rule["pattern"])
    )
    if (rules or _raw("ROBOTS_HEADER_FROM_METADATA") is True) and not _has_robots_tag_middleware():
        messages.append(
            checks.Warning(
                "ROBOTS_HEADER_RULES or ROBOTS_HEADER_FROM_METADATA is set but RobotsTagMiddleware is not "
                "in MIDDLEWARE, so no X-Robots-Tag header is sent from them.",
                hint=f"Add {_ROBOTS_TAG_MIDDLEWARE!r} to MIDDLEWARE.",
                id="seo_suite.W036",
            )
        )
    return messages


# --- AI crawler presets (E033, I030) --------------------------------------------


def check_ai_crawler_data(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """E033 / I030: the shipped crawler list loads; nudge when its review is over a year old.

    Info level, so ``check --fail-level WARNING`` in CI is not affected. Findings in the
    live robots.txt are reported by ``seo_robots_presets --check``: checks do not query
    the database.
    """
    from . import ai_crawlers

    try:
        data = ai_crawlers.presets()
    except Exception as exc:  # noqa: BLE001 - a broken install becomes a message
        return [
            checks.Error(
                f"The AI crawler data file (seo_suite/data/ai_crawlers.json) cannot be loaded: {exc}",
                hint="Reinstall django-seo-suite; the robots.txt admin hides the AI crawler presets until then.",
                id="seo_suite.E033",
            )
        ]
    if not ai_crawlers.is_stale(data):
        return []
    return [
        checks.Info(
            f"The AI crawler presets were last reviewed on {data.reviewed.isoformat()}, more than a year ago. "
            "Operators rename and add crawlers often.",
            hint="Upgrade django-seo-suite for a reviewed list, then run 'manage.py seo_robots_presets --refresh'.",
            id="seo_suite.I030",
        )
    ]


# --- site-verification meta tags (E034) ---------------------------------------------


def check_verification(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """E034: every ``VERIFICATION`` entry must be valid; invalid ones are not rendered."""
    from .verification import safe_build_table

    return [
        checks.Error(
            f"{problem}.",
            hint='Paste only the token from the content="..." attribute, not the whole <meta> tag. '
            "Invalid entries are left out of the page. For anything else, use extra_head.",
            id="seo_suite.E034",
        )
        for problem in safe_build_table(_raw("VERIFICATION")).problems
    ]


# --- purging tables that grow (E010, E011, W010) ---


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_whole(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


# key -> (test of a usable value, what it should be)
_PURGE_SETTINGS = {
    "PURGE_BATCH_SIZE": (lambda v: v is None or (_is_whole(v) and v > 0), "a positive integer or None"),
    "PURGE_SLEEP": (lambda v: v is None or (_is_number(v) and v >= 0), "seconds (0 or more) or None"),
    "PURGE_ADMIN_MAX_SECONDS": (lambda v: _is_number(v) and v > 0, "seconds, more than 0"),
}


def check_purge_settings(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """E010: the purge settings must be in range, or a purge fails only when it runs."""
    messages: list[checks.CheckMessage] = []
    for key, (usable, expected) in _PURGE_SETTINGS.items():
        value = _raw(key)
        if not usable(value):
            messages.append(
                checks.Error(
                    f"SEO_SUITE[{key!r}] = {value!r} is not usable: it must be {expected}.",
                    hint="Fix the value or remove the key to use the default.",
                    id="seo_suite.E010",
                )
            )
    return messages


def _purge_target_problems(target) -> tuple[list[str], bool]:
    """Problems of one target, and whether it keeps rows bounded (retention or row cap)."""
    from django.db import models

    problems: list[str] = []
    bounded = False
    for label, getter in (("retention", target.retention_days), ("row cap", target.row_cap_value)):
        try:
            value = getter()
        except Exception as exc:  # noqa: BLE001 - a broken setting becomes a message
            problems.append(f"its {label} cannot be read ({type(exc).__name__}: {exc})")
            continue
        if value is not None and not (_is_whole(value) and value >= 0):
            problems.append(f"its {label} is {value!r}, not a whole number of 0 or more")
        elif value:
            bounded = True
    try:
        model = target.model
        if target.age_field and not isinstance(model._meta.get_field(target.age_field), models.DateField):
            problems.append(f"its age field {target.age_field!r} is not a date or datetime field")
    except Exception as exc:  # noqa: BLE001
        problems.append(f"its table or age field cannot be loaded ({type(exc).__name__}: {exc})")
    return problems, bounded


def _age_field_indexed(target) -> bool:
    """Whether the age field leads an index: the purge finds old rows through it."""
    meta = target.model._meta
    field = meta.get_field(target.age_field)
    if field.db_index or field.unique:
        return True
    return any(index.fields and index.fields[0].lstrip("-") == target.age_field for index in meta.indexes)


def check_purge_targets(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """E011 / W010 / W011: every registered purge target is usable, bounded and finds old rows by an index."""
    from .maintenance import purge_registry

    messages: list[checks.CheckMessage] = []
    for target in purge_registry.get_all():
        problems, bounded = _purge_target_problems(target)
        for problem in problems:
            messages.append(
                checks.Error(
                    f"Purge target {target.name!r}: {problem}.",
                    hint="seo_purge cannot purge it until this is fixed.",
                    id="seo_suite.E011",
                )
            )
        if not problems and target.age_field and not _age_field_indexed(target):
            messages.append(
                checks.Warning(
                    f"Purge target {target.name!r}: its age field {target.age_field!r} has no index, so every "
                    "purge by age reads the rows the retention keeps.",
                    hint="Add db_index=True to the field (in the table's first migration, before it grows).",
                    id="seo_suite.W011",
                )
            )
        if not problems and not bounded:
            messages.append(
                checks.Warning(
                    f"Purge target {target.name!r} has neither a retention period nor a row cap, "
                    "so its table can grow without limit.",
                    hint="Set its retention setting (days) or its row cap, or run seo_purge yourself.",
                    id="seo_suite.W010",
                )
            )
    return messages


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
)

#: Checks that run only under ``manage.py check --deploy``.
DEPLOY_CHECKS = (check_indexing_guard_deploy,)


def register_checks() -> None:
    """Register every check under the ``seo_suite`` tag (called from ``AppConfig.ready``)."""
    for check in ALL_CHECKS:
        checks.register(check, TAG)
    for check in DEPLOY_CHECKS:
        checks.register(check, TAG, deploy=True)
