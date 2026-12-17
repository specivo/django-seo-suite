"""System checks of the redirects app (IDs 020–029, tag ``seo_suite``).

Registered from ``RedirectsConfig.ready()``, so they run only when the app is installed.

========================  =======  ===========================================================
ID                        Level    Condition
========================  =======  ===========================================================
``seo_suite.E020``        Error    ``REDIRECTS_REGEX`` or ``REDIRECTS_TRACK_HITS`` is not a boolean
``seo_suite.W020``        Warning  ``RedirectMiddleware`` is not in ``MIDDLEWARE``: rules do nothing
``seo_suite.W021``        Warning  ``RedirectMiddleware`` is listed below ``CommonMiddleware`` or ``LocaleMiddleware``
``seo_suite.W022``        Warning  enabled regex rules exist while ``REDIRECTS_REGEX`` is off (database check)
``seo_suite.E021``        Error    a model opted in to automatic redirects names no tracked field, an unknown
                                   field, or has no ``get_absolute_url()``: its URL changes are never seen
``seo_suite.E022``        Error    a 404 log setting is malformed: ``NOT_FOUND_LOG`` or
                                   ``NOT_FOUND_LOG_PRUNE_IN_REQUEST`` not a boolean, or ``NOT_FOUND_LOG_IGNORE``
                                   not ``None`` or a list of regexes that compile
``seo_suite.E023``        Error    ``REDIRECTS_IMPORT_STORAGE`` is not ``None`` or an alias of ``STORAGES``
========================  =======  ===========================================================

W022 reads the database, so it carries Django's ``database`` tag and runs only
when a command asks for database checks (``migrate``, ``check --database default``).
"""

from __future__ import annotations

from django.core import checks

from seo_suite.checks import TAG, _raw

MIDDLEWARE_PATH = "seo_suite.contrib.redirects.middleware.RedirectMiddleware"
_MUST_BE_BELOW = (
    "django.middleware.common.CommonMiddleware",
    "django.middleware.locale.LocaleMiddleware",
)
_BOOLEAN_KEYS = ("REDIRECTS_REGEX", "REDIRECTS_TRACK_HITS")


def check_boolean_settings(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """E020: the redirect switches must be ``True`` or ``False`` (a string ``"False"`` is true)."""
    bad = [key for key in _BOOLEAN_KEYS if not isinstance(_raw(key), bool)]
    return [
        checks.Error(
            f"SEO_SUITE[{key!r}] = {_raw(key)!r} is not a boolean.",
            hint="Set it to True or False.",
            id="seo_suite.E020",
        )
        for key in bad
    ]


def check_middleware(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """W020 / W021: the middleware is installed, above the middleware whose 404 fixes must win."""
    from django.conf import settings

    middleware = list(getattr(settings, "MIDDLEWARE", None) or [])
    if MIDDLEWARE_PATH not in middleware:
        return [
            checks.Warning(
                "seo_suite.contrib.redirects is installed but its middleware is not in MIDDLEWARE, "
                "so redirect rules are never applied.",
                hint=f"Add {MIDDLEWARE_PATH!r} to MIDDLEWARE, directly after SecurityMiddleware.",
                id="seo_suite.W020",
            )
        ]
    position = middleware.index(MIDDLEWARE_PATH)
    above = [path for path in _MUST_BE_BELOW if path in middleware[:position]]
    if not above:
        return []
    return [
        checks.Warning(
            f"RedirectMiddleware is listed below {', '.join(above)}.",
            hint="Move it above them (directly after SecurityMiddleware), so APPEND_SLASH and language "
            "redirects are applied before a redirect rule.",
            id="seo_suite.W021",
        )
    ]


def check_regex_rows(app_configs=None, databases=None, **kwargs) -> list[checks.CheckMessage]:
    """W022: enabled regex rules are kept but ignored while ``REDIRECTS_REGEX`` is off."""
    if not databases or _raw("REDIRECTS_REGEX") is True:
        return []
    from django.db import router

    from .models import Redirect

    alias = router.db_for_read(Redirect)
    if alias not in databases:
        return []
    try:
        count = Redirect.objects.using(alias).filter(match_type=Redirect.REGEX, enabled=True).count()
    except Exception:  # noqa: BLE001 - table not migrated yet, database down
        return []
    if not count:
        return []
    return [
        checks.Warning(
            f"There are {count} enabled regex redirect rules, but SEO_SUITE['REDIRECTS_REGEX'] is off, "
            "so they are ignored.",
            hint="Set SEO_SUITE['REDIRECTS_REGEX'] = True, or disable the regex rules.",
            id="seo_suite.W022",
        )
    ]


# --- automatic redirects (F02) ----------------------------------------------------


def _auto_redirect_models():
    """(model, fields) of every concrete model opted in by the mixin or the registry."""
    from django.apps import apps

    from .auto import registered_models
    from .mixins import AutoRedirectMixin

    found = [
        (model, model.seo_redirect_fields)
        for model in apps.get_models()
        if issubclass(model, AutoRedirectMixin) and not model._meta.proxy
    ]
    found += [(model, config.fields) for model, config in registered_models().items()]
    return found


def _auto_redirect_problem(model, fields) -> str | None:
    from django.core.exceptions import FieldDoesNotExist

    if isinstance(fields, str) or not isinstance(fields, (tuple, list)) or not fields:
        return "names no field that can change its URL (seo_redirect_fields / fields must be a non-empty tuple)"
    for name in fields:
        try:
            field = model._meta.get_field(name)
        except (FieldDoesNotExist, TypeError):
            return f"tracks {name!r}, which is not a field of the model"
        if getattr(field, "attname", None) is None or not field.concrete:
            return f"tracks {name!r}, which is not a column of the model"
    if not callable(getattr(model, "get_absolute_url", None)):
        return "has no get_absolute_url()"
    return None


def check_auto_redirect_models(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """E021: an opted-in model whose configuration means no URL change is ever detected."""
    errors = []
    for model, fields in _auto_redirect_models():
        problem = _auto_redirect_problem(model, fields)
        if problem:
            errors.append(
                checks.Error(
                    f"{model._meta.label} uses automatic redirects but {problem}.",
                    hint="List the fields get_absolute_url() reads, e.g. seo_redirect_fields = ('slug',).",
                    obj=model,
                    id="seo_suite.E021",
                )
            )
    return errors


# --- 404 log (F03) -------------------------------------------------------------------
# NOT_FOUND_LOG_RETENTION_DAYS and NOT_FOUND_LOG_MAX_ROWS are checked as the "notfound"
# purge target's retention and row cap (seo_suite.E011).


def _ignore_problems(value) -> list[str]:
    import re

    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        return [f"is {type(value).__name__}, not a list of regular expressions"]
    problems = []
    for pattern in value:
        if not isinstance(pattern, str):
            problems.append(f"has {pattern!r}, which is not a string")
            continue
        try:
            re.compile(pattern)
        except re.error as exc:
            problems.append(f"has {pattern!r}, which does not compile ({exc})")
    return problems


def check_not_found_log_settings(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """E022: a malformed 404 log setting would turn the log off, or log what should be skipped, silently."""
    errors = [
        checks.Error(
            f"SEO_SUITE[{key!r}] = {_raw(key)!r} is not a boolean.",
            hint="Set it to True or False.",
            id="seo_suite.E022",
        )
        for key in ("NOT_FOUND_LOG", "NOT_FOUND_LOG_PRUNE_IN_REQUEST")
        if not isinstance(_raw(key), bool)
    ]
    errors += [
        checks.Error(
            f"SEO_SUITE['NOT_FOUND_LOG_IGNORE'] {problem}.",
            hint="Use a list of regular expressions, e.g. DEFAULT_NOT_FOUND_IGNORE + [r'^/reset/'] "
            "(from seo_suite.conf), or None for the defaults.",
            id="seo_suite.E022",
        )
        for problem in _ignore_problems(_raw("NOT_FOUND_LOG_IGNORE"))
    ]
    return errors


def check_import_storage(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """E023: the storage alias for uploaded import files must exist (else every admin import fails)."""
    from django.conf import settings

    alias = _raw("REDIRECTS_IMPORT_STORAGE")
    if alias is None:
        return []
    aliases = getattr(settings, "STORAGES", None) or {}
    if isinstance(alias, str) and alias in aliases:
        return []
    return [
        checks.Error(
            f"SEO_SUITE['REDIRECTS_IMPORT_STORAGE'] = {alias!r} is not an alias of STORAGES, so uploaded "
            "redirect imports cannot be stored.",
            hint="Use None (Django's default storage) or the name of a STORAGES entry, ideally a private, "
            f"non-listable one. Defined aliases: {', '.join(map(repr, aliases)) or 'none'}.",
            id="seo_suite.E023",
        )
    ]


ALL_CHECKS = (
    check_boolean_settings,
    check_middleware,
    check_auto_redirect_models,
    check_not_found_log_settings,
    check_import_storage,
)
DATABASE_CHECKS = (check_regex_rows,)


def register_checks() -> None:
    for check in ALL_CHECKS:
        checks.register(check, TAG)
    for check in DATABASE_CHECKS:
        checks.register(check, TAG, checks.Tags.database)
