"""``seo_check``: find technical SEO mistakes in a site's output (see ``manage.py seo_check --help``).

Public (SemVer): :class:`Rule`, :class:`Finding`, :data:`rule_registry` and :class:`Page`
(also from ``seo_suite.extension``); :class:`CheckRun` (the ``run`` rules receive: its
documented attributes and methods), :class:`DuplicateGroup`, :class:`TargetFacts`,
:data:`SEVERITIES` and :data:`MODES`; and what ``Page.head`` holds:
:class:`seo_suite.htmlpage.PageData` and :class:`~seo_suite.htmlpage.JsonLdBlock`.
Everything else in this package is internal.
"""

from .page import Page
from .registry import MODES, SEVERITIES, Finding, Rule, rule_registry

__all__ = [
    "MODES",
    "SEVERITIES",
    "CheckRun",
    "DuplicateGroup",
    "Finding",
    "Page",
    "Rule",
    "TargetFacts",
    "rule_registry",
]

_LAZY = {"CheckRun": ".run", "DuplicateGroup": ".run", "TargetFacts": ".evaluate"}


def __getattr__(name: str):
    # The runner is imported only when used: a request never loads it.
    if name in _LAZY:
        from importlib import import_module

        return getattr(import_module(_LAZY[name], __name__), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
