"""``SEO_SUITE["CHECKS"]``: reading it for a run, and the problems system checks ``E050``/``W050`` report.

::

    SEO_SUITE = {
        "CHECKS": {
            "URL_SOURCES": ["sitemaps", "seopath"],   # or dotted paths of callables
            "RULES": {"description": "off", "title.length": "warning"},
            "TITLE_LENGTH": (10, 60),
            "DESCRIPTION_LENGTH": (50, 160),
            "MAX_PAGE_BYTES": 5_000_000,
        },
    }

The dict is deep-merged over the defaults, so a project sets only what it changes.
Nothing here runs unless ``seo_check`` runs.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from django.utils.module_loading import import_string

from ..conf import DEFAULTS, get_settings
from .registry import SEVERITIES, matches, severity_rank

__all__ = ["BUILTIN_SOURCES", "OFF", "CheckSettings", "load_settings", "settings_errors", "settings_warnings"]

#: URL source names built into the package.
BUILTIN_SOURCES = ("sitemaps", "seopath", "objects")
#: Value of ``RULES`` that switches a rule off.
OFF = "off"


def _defaults() -> dict:
    return DEFAULTS["CHECKS"]


def _raw() -> Any:
    try:
        return get_settings()._merged.get("CHECKS")
    except Exception:  # noqa: BLE001 - a malformed SEO_SUITE must not crash the check run
        return None


def _bounds_problem(value) -> str | None:
    if (
        isinstance(value, list | tuple)
        and len(value) == 2
        and all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in value)
        and value[0] <= value[1]
    ):
        return None
    return "must be (minimum, maximum) whole numbers of 0 or more, minimum first"


def _source_problem(name) -> str | None:
    if not isinstance(name, str) or not name:
        return f"{name!r} is not a source name or a dotted path"
    if name in BUILTIN_SOURCES:
        return None
    if "." not in name:
        return f"unknown source {name!r} (built in: {', '.join(BUILTIN_SOURCES)})"
    try:
        target = import_string(name)
    except Exception as exc:  # noqa: BLE001 - any import failure is reported
        return f"{name!r} cannot be imported ({type(exc).__name__}: {exc})"
    return None if callable(target) else f"{name!r} is not callable"


def settings_errors(value=None) -> list[str]:
    """Problems that make a run fail or silently check less (``E050``)."""
    value = _raw() if value is None else value
    if not isinstance(value, dict):
        return [f"SEO_SUITE['CHECKS'] must be a dict, not {type(value).__name__}"]
    problems = []
    sources = value.get("URL_SOURCES")
    if not isinstance(sources, list | tuple):
        problems.append("URL_SOURCES must be a list of source names or dotted paths")
    else:
        problems += [f"URL_SOURCES: {p}" for p in map(_source_problem, sources) if p]
    for key in ("TITLE_LENGTH", "DESCRIPTION_LENGTH"):
        problem = _bounds_problem(value.get(key))
        if problem:
            problems.append(f"{key} {problem}")
    size = value.get("MAX_PAGE_BYTES")
    if not (isinstance(size, int) and not isinstance(size, bool) and size > 0):
        problems.append("MAX_PAGE_BYTES must be a whole number above 0")
    if not isinstance(value.get("RULES"), dict):
        problems.append("RULES must be a dict of rule id or prefix -> 'error', 'warning', 'info' or 'off'")
    return problems


def settings_warnings(value=None) -> list[str]:
    """Keys or rule names that are ignored (``W050``): likely typos."""
    from .registry import rule_registry

    value = _raw() if value is None else value
    if not isinstance(value, dict):
        return []
    problems = [f"unknown key {key!r}" for key in value if key not in _defaults()]
    rules = value.get("RULES")
    for selector, severity in rules.items() if isinstance(rules, dict) else ():
        if not isinstance(selector, str) or not rule_registry.known(selector):
            problems.append(f"RULES: {selector!r} names no registered rule")
        if severity not in (*SEVERITIES, OFF):
            problems.append(f"RULES[{selector!r}] = {severity!r}: use 'error', 'warning', 'info' or 'off'")
    return problems


class CheckSettings:
    """The ``CHECKS`` values one run uses (a bad value falls back to the default; ``E050`` reports it)."""

    def __init__(self, value: dict | None = None):
        value = _raw() if value is None else value
        value = value if isinstance(value, dict) else {}
        defaults = _defaults()

        def pick(key, problem: Callable[[Any], str | None]):
            candidate = value.get(key, defaults[key])
            return candidate if problem(candidate) is None else defaults[key]

        self.url_sources: list = list(pick("URL_SOURCES", lambda v: None if isinstance(v, list | tuple) else "x"))
        self.title_length = tuple(pick("TITLE_LENGTH", _bounds_problem))
        self.description_length = tuple(pick("DESCRIPTION_LENGTH", _bounds_problem))
        self.max_page_bytes = int(
            pick("MAX_PAGE_BYTES", lambda v: None if isinstance(v, int) and not isinstance(v, bool) and v > 0 else "x")
        )
        rules = value.get("RULES")
        self.rules: dict[str, str] = {
            str(k): v for k, v in (rules.items() if isinstance(rules, dict) else ()) if v in (*SEVERITIES, OFF)
        }

    def severity_for(self, rule_id: str, default: str) -> str:
        """The severity ``RULES`` gives ``rule_id`` (longest matching selector wins), else ``default``."""
        best = None
        for selector, severity in self.rules.items():
            if matches(rule_id, selector) and (best is None or len(selector) > len(best[0])):
                best = (selector, severity)
        return best[1] if best else default


def load_settings() -> CheckSettings:
    return CheckSettings()


def at_least(severity: str, threshold: str) -> bool:
    """Whether ``severity`` is ``threshold`` or worse."""
    return severity_rank(severity) <= severity_rank(threshold)
