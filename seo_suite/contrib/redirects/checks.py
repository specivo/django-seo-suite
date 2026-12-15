"""System checks of the redirects app (IDs 020–029, tag ``seo_suite``).

Registered from ``RedirectsConfig.ready()``, so they run only when the app is installed.

========================  =======  ===========================================================
ID                        Level    Condition
========================  =======  ===========================================================
``seo_suite.E020``        Error    ``REDIRECTS_REGEX`` or ``REDIRECTS_TRACK_HITS`` is not a boolean
``seo_suite.W020``        Warning  ``RedirectMiddleware`` is not in ``MIDDLEWARE``: rules do nothing
``seo_suite.W021``        Warning  ``RedirectMiddleware`` is listed below ``CommonMiddleware`` or ``LocaleMiddleware``
``seo_suite.W022``        Warning  enabled regex rules exist while ``REDIRECTS_REGEX`` is off (database check)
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


ALL_CHECKS = (check_boolean_settings, check_middleware)
DATABASE_CHECKS = (check_regex_rows,)


def register_checks() -> None:
    for check in ALL_CHECKS:
        checks.register(check, TAG)
    for check in DATABASE_CHECKS:
        checks.register(check, TAG, checks.Tags.database)
