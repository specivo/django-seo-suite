"""Rules, findings and the rule registry of ``seo_check``.

A rule looks at one evaluated page at a time (:meth:`Rule.check_page`) and,
optionally, at the whole run once the last page is done (:meth:`Rule.finish`),
and returns :class:`Finding` objects. Rules are registered on
:data:`rule_registry`, keyed by their id; registering an id again replaces the
rule, so extension discovery may run twice::

    from seo_suite.extension import Finding, Rule, rule_registry

    class OgImageMissing(Rule):
        id = "myext.og_image_missing"
        severity = "warning"
        description = "Page has no og:image."
        hint = "Set og_image on the object or in SITE_DEFAULTS."
        modes = frozenset({"render", "http"})

        def check_page(self, page, run):
            if page.indexable and not page.head.og.get("og:image"):
                yield Finding(self.id, page.url, "no og:image")

    rule_registry.register(OgImageMissing())

Core rule ids have no prefix (``title.missing``); an extension must use its own
first segment (a later core family could otherwise collide with it), and
``internal.*`` is reserved for the runner. ``--select``/``--ignore`` and
``SEO_SUITE["CHECKS"]["RULES"]`` match a finding id or a dotted prefix of it
(``title`` selects ``title.*``); they apply to each finding, and the ``RULES``
setting overrides a severity the finding set itself. Rules run in id order;
do not rely on it.
"""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from importlib import import_module
from typing import Any

__all__ = [
    "MODES",
    "SEVERITIES",
    "Finding",
    "Rule",
    "RuleRegistry",
    "matches",
    "rule_registry",
    "severity_rank",
]

#: Severities, most severe first.
SEVERITIES = ("error", "warning", "info")
#: Evaluation modes: metadata only, rendered in-process, fetched over HTTP.
MODES = frozenset({"resolve", "render", "http"})
_ID = re.compile(r"^[a-z0-9_]+(\.[a-z0-9_]+)+$")
#: Finding ids the runner itself reports; rules cannot register them.
INTERNAL = "internal"
logger = logging.getLogger("seo_suite")


def severity_rank(severity: str) -> int:
    """0 for ``error``, 1 for ``warning``, 2 for ``info``; 3 for anything else."""
    try:
        return SEVERITIES.index(severity)
    except ValueError:
        return len(SEVERITIES)


def matches(rule_id: str, selector: str) -> bool:
    """Whether ``selector`` (an id or a dotted prefix) names ``rule_id``."""
    return rule_id == selector or rule_id.startswith(selector + ".")


@dataclass(frozen=True)
class Finding:
    """One mistake found on one URL (``url`` is ``None`` for a site-wide finding).

    ``severity`` ``None`` means the rule's severity; either way the ``RULES``
    setting has the last word. ``detail`` is a JSON value with the facts behind
    ``message`` (a dict is usual; anything else JSON cannot hold is written with
    ``str()``). ``path`` points inside the page: a JSON path such as
    ``$.offers.priceCurrency``, or the ``href`` of a link. Adding a field is minor.
    """

    rule_id: str
    url: str | None
    message: str
    severity: str | None = None
    detail: Any = None
    path: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.rule_id, str) or not _ID.match(self.rule_id):
            raise ValueError(f"Finding rule_id {self.rule_id!r} must be a dotted lower-case slug")
        if self.severity is not None and self.severity not in SEVERITIES:
            raise ValueError(f"Finding severity must be one of {SEVERITIES}, not {self.severity!r}")


class Rule:
    """Base class of a check rule. Subclass it, set the attributes, override one or both hooks.

    - ``id``: dotted slug, unique; ``severity``: ``"error"``, ``"warning"`` or ``"info"``.
    - ``description``: what is wrong, one line; ``hint``: how to fix it.
    - ``modes``: the evaluation modes the rule can judge (``resolve`` sees metadata
      only: no status, headers or template output).
    - ``emits``: the finding ids the rule reports when it is more than ``id``
      (``--select``, ``--ignore``, ``RULES`` and ``--list-rules`` know each one;
      a finding with another id is refused as a rule failure).
    - ``default_enabled``: ``False`` for an opt-in rule, which runs only when a
      ``--select`` names it (or one of its ids).
    - :meth:`check_page` runs for every evaluated page; :meth:`finish` runs once
      after the last page of a run (site-wide rules, reading what they stored
      through ``run``). Both return an iterable of :class:`Finding`.

    A rule is an instance shared by a whole run: keep no per-page state on it,
    store it through ``run`` (memory-bounded, and it survives chunked runs), and
    use ``run`` only from the thread that called the hook. Rules run under a
    guard that refuses database writes (reported as ``internal.write_refused``).
    A rule that raises is logged once and reported once as ``internal.rule_failed``.
    ``page`` and everything on it are read-only.
    """

    id: str = ""
    severity: str = "warning"
    description: str = ""
    hint: str = ""
    modes: frozenset = MODES
    emits: frozenset = frozenset()
    default_enabled: bool = True

    @property
    def finding_ids(self) -> frozenset:
        """The ids of the findings this rule may report: ``emits``, or just ``id``."""
        return frozenset(self.emits) or frozenset({self.id})

    def check_page(self, page, run) -> Iterable[Finding]:
        return ()

    def finish(self, run) -> Iterable[Finding]:
        return ()

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.id}>"


def _validate(rule: Rule) -> None:
    if not isinstance(rule, Rule):
        raise TypeError(f"register a Rule instance, not {rule!r}")
    if not isinstance(rule.id, str) or not _ID.match(rule.id):
        raise ValueError(f"rule id {rule.id!r} must be a dotted lower-case slug such as 'myext.og_image'")
    for finding_id in rule.finding_ids:
        if not isinstance(finding_id, str) or not _ID.match(finding_id):
            raise ValueError(f"rule {rule.id}: emitted id {finding_id!r} must be a dotted lower-case slug")
        if finding_id.split(".", 1)[0] == INTERNAL:
            raise ValueError(f"rule {rule.id}: ids under '{INTERNAL}.' are reserved for seo_check itself")
    if rule.severity not in SEVERITIES:
        raise ValueError(f"rule {rule.id}: severity must be one of {SEVERITIES}, not {rule.severity!r}")
    modes = frozenset(rule.modes)
    if not modes or not modes <= MODES:
        raise ValueError(f"rule {rule.id}: modes must be a non-empty subset of {sorted(MODES)}")


class RuleRegistry:
    """The registered rules, keyed by id."""

    def __init__(self, core: str | None = None) -> None:
        self._rules: dict[str, Rule] = {}
        self._lock = threading.RLock()  # the core import re-enters through register_default
        self._core = core

    def _ensure_core(self) -> None:
        """Import the core rule modules once, on first read (nothing is imported at startup).

        Under the lock, so no reader sees half the core rules; a failed import is retried.
        """
        if self._core is None:
            return
        with self._lock:
            if self._core is not None:
                import_module(self._core)
                self._core = None

    def register(self, rule: Rule) -> Rule:
        """Add ``rule`` (an instance); an id registered before is replaced. Returns the rule."""
        _validate(rule)
        with self._lock:
            previous = self._rules.get(rule.id)
            if previous is not None and type(previous) is not type(rule):
                logger.info("seo_suite: seo_check rule %s: %r replaces %r", rule.id, rule, previous)
            self._rules[rule.id] = rule
        return rule

    def register_default(self, rule: Rule) -> Rule:
        """Add ``rule`` unless its id is taken (core rules: an extension's replacement wins)."""
        _validate(rule)
        with self._lock:
            return self._rules.setdefault(rule.id, rule)

    def unregister(self, rule_id: str) -> None:
        self._ensure_core()
        with self._lock:
            self._rules.pop(rule_id, None)

    def get(self, rule_id: str) -> Rule | None:
        self._ensure_core()
        return self._rules.get(rule_id)

    def all(self) -> list[Rule]:
        self._ensure_core()
        return list(self._rules.values())

    def ids(self) -> list[str]:
        self._ensure_core()
        return list(self._rules)

    def __iter__(self) -> Iterator[Rule]:
        return iter(self.all())

    def __contains__(self, rule_id: object) -> bool:
        self._ensure_core()
        return rule_id in self._rules

    def finding_ids(self) -> set[str]:
        """Every finding id a registered rule may report."""
        return {finding_id for rule in self.all() for finding_id in rule.finding_ids}

    def known(self, selector: str) -> bool:
        """Whether ``selector`` names at least one finding id (an ``internal`` one included)."""
        if selector.split(".", 1)[0] == INTERNAL:
            return True
        return any(matches(finding_id, selector) for finding_id in self.finding_ids())


#: The registry every run reads. Core rules register on import of ``seo_suite.checking.rules``.
rule_registry = RuleRegistry(core="seo_suite.checking.rules")
