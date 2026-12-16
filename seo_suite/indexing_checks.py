"""System checks for indexing control: the indexing guard, robots values, the X-Robots-Tag header,
AI crawler presets and site-verification tags (``E030``-``E034``, ``W030``-``W036``, ``I030``).

Registered with the other checks through ``seo_suite.checks.ALL_CHECKS``; the
ID table is in that module's docstring.
"""

from __future__ import annotations

import re
from typing import Any

from django.core import checks


def _raw(key: str) -> Any:
    from .checks import _raw as raw

    return raw(key)


def _load(value: Any) -> tuple[Any, str | None]:
    from .checks import _load as load

    return load(value)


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
