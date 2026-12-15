"""Check every redirect rule: loops, chains, self redirects, bad stored data, regex overlaps.

:func:`check_redirects` is what ``seo_redirects check`` runs; other code (the
site-wide ``seo_check`` command) calls it as a function.

Rules are read in primary-key windows (``iterator()`` does not stream on MySQL
and MariaDB). Requests differ by site and language, so the rule graph is built
once per combination of the sites and languages the rules name, plus "any other
site" and "any other language". In each, a source maps to the rule that request
would hit, and an iterative depth-first walk finds cycles and chains in
O(rules + edges). Regex rules are then tested against the internal targets that
no exact rule catches: O(targets × regex rules), so that step honours
``max_seconds`` and the report says ``partial`` when the budget ran out.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from . import normalise
from .regex import MAX_REGEX_PATH, pattern_problem, safe_pattern, template_problem

WINDOW = 2000
_REDIRECTS = (301, 302, 307, 308)
_FIELDS = ("id", "source", "match_type", "site_id", "site_scope", "language", "target", "status")


@dataclass(frozen=True)
class Finding:
    level: str  # "error" or "warning"
    rule_ids: tuple[int, ...]
    message: str

    def as_dict(self) -> dict:
        return {"level": self.level, "rules": list(self.rule_ids), "message": self.message}


@dataclass
class CheckReport:
    rules: int = 0
    findings: list[Finding] = field(default_factory=list)
    partial: bool = False

    @property
    def errors(self) -> list[Finding]:
        return [f for f in self.findings if f.level == "error"]

    @property
    def warnings(self) -> list[Finding]:
        return [f for f in self.findings if f.level == "warning"]

    def add(self, level: str, rule_ids, message: str) -> None:
        self.findings.append(Finding(level, tuple(rule_ids), message))


@dataclass(frozen=True)
class _Rule:
    id: int
    source: str
    match_type: str
    site_id: int | None
    site_scope: int
    language: str
    target: str
    status: int
    path: str | None  # normalised internal target path


class _Budget:
    def __init__(self, max_seconds: float | None):
        self.deadline = None if max_seconds is None else time.monotonic() + max_seconds

    def spent(self) -> bool:
        return self.deadline is not None and time.monotonic() >= self.deadline


def _load(site: int | None) -> tuple[list[_Rule], list[_Rule]]:
    from .models import Redirect

    exact, regex = [], []
    last = 0
    while True:
        qs = Redirect.objects.filter(pk__gt=last, enabled=True)
        if site is not None:
            qs = qs.filter(site_scope__in=[0, site])
        rows = list(qs.order_by("pk").values_list(*_FIELDS)[:WINDOW])
        if not rows:
            return exact, regex
        for values in rows:
            rule = _Rule(*values, path=normalise.target_path(values[6]) if values[7] in _REDIRECTS else None)
            (regex if rule.match_type == normalise.REGEX else exact).append(rule)
        last = rows[-1][0]


# --- stored data ------------------------------------------------------------------


def _stored_problem(rule: _Rule) -> str | None:
    if rule.match_type == normalise.REGEX:
        problem = pattern_problem(rule.source)
        if problem:
            return f"regex {rule.source!r} is unusable: {problem}"
        return template_problem(rule.source, rule.target) if rule.target else None
    try:
        if normalise.normalise_path(rule.source) != rule.source:
            return f"source {rule.source!r} is not normalised (written without save()?)"
    except ValueError as exc:
        return f"source {rule.source!r} is not a path: {exc}"
    kind = normalise.target_kind(rule.target)
    if rule.status in _REDIRECTS and kind not in (normalise.TARGET_INTERNAL, normalise.TARGET_EXTERNAL):
        return f"target {rule.target!r} is not a usable redirect target"
    return None


def _check_stored(rules: list[_Rule], report: CheckReport) -> None:
    for rule in rules:
        problem = _stored_problem(rule)
        if problem:
            report.add("error", [rule.id], problem)
        elif rule.match_type == normalise.EXACT and rule.path == rule.source:
            report.add("error", [rule.id], f"{rule.source} redirects to itself")


# --- graph per site and language -------------------------------------------------


def _contexts(exact: list[_Rule], site: int | None) -> list[tuple[int | None, str]]:
    sites = [site] if site is not None else sorted({r.site_scope for r in exact if r.site_scope}) + [None]
    languages = sorted({r.language for r in exact if r.language}) + [""]
    return [(s, lang) for s in sites for lang in languages]


def _rank(rule: _Rule, site_id: int | None, language: str) -> int:
    return normalise.specificity(rule.site_id, rule.language, site_id, language)


def _table(exact: list[_Rule], site_id: int | None, language: str) -> dict[str, _Rule]:
    """Source → the rule a request on ``site_id`` in ``language`` would hit."""
    table: dict[str, _Rule] = {}
    for rule in exact:
        if rule.site_id not in (None, site_id) or not normalise.language_applies(rule.language, language):
            continue
        best = table.get(rule.source)
        if best is None or _rank(rule, site_id, language) > _rank(best, site_id, language):
            table[rule.source] = rule
    return table


def _follow(start: _Rule, table: dict[str, _Rule], state: dict[int, int]) -> tuple[list[_Rule], _Rule | None]:
    """Walk from ``start`` until a dead end or a visited rule; return the new path and where it stopped."""
    path: list[_Rule] = []
    rule: _Rule | None = start
    while rule is not None and not state.get(rule.id):
        state[rule.id] = 1
        path.append(rule)
        rule = table.get(rule.path) if rule.path else None
    return path, rule


def _walk(table: dict[str, _Rule], cycles: set, chains: dict) -> None:
    """Iterative DFS: record cycles (sets of rule ids) and chain ends (rule id → final target)."""
    state: dict[int, int] = {}  # 1 on the current path, 2 finished
    for start in table.values():
        if state.get(start.id):
            continue
        path, stop = _follow(start, table, state)
        on_cycle: set[int] = set()
        if stop is not None and state.get(stop.id) == 1:
            ids = [r.id for r in path]
            on_cycle = set(ids[ids.index(stop.id) :])
            cycles.add(frozenset(on_cycle))
        for item in path:
            state[item.id] = 2
            if item.id not in on_cycle and item.path in table:
                chains.setdefault(item.id, _final(item, table))


def _final(rule: _Rule, table: dict[str, _Rule]) -> str:
    seen = set()
    while rule.path and rule.path in table and rule.id not in seen:
        seen.add(rule.id)
        rule = table[rule.path]
    return rule.target or str(rule.status)


def _check_graph(exact: list[_Rule], site: int | None, report: CheckReport) -> None:
    cycles: set = set()
    chains: dict[int, str] = {}
    for site_id, language in _contexts(exact, site):
        _walk(_table(exact, site_id, language), cycles, chains)
    for cycle in sorted(cycles, key=sorted):
        report.add("error", sorted(cycle), f"redirect loop between rules {', '.join(map(str, sorted(cycle)))}")
    in_cycle = set().union(*cycles) if cycles else set()
    for rule_id, final in sorted(chains.items()):
        if rule_id not in in_cycle:
            report.add("warning", [rule_id], f"chain: rule {rule_id} is redirected again, ending at {final}")


# --- regex rules -----------------------------------------------------------------


def _check_regex(exact: list[_Rule], regex: list[_Rule], report: CheckReport, budget: _Budget) -> None:
    # Only patterns the heuristic accepts run here, as at request time (stored ones may predate it).
    compiled = [(rule, safe_pattern(rule.source)) for rule in regex]
    compiled = [(rule, pattern) for rule, pattern in compiled if pattern is not None]
    for rule, pattern in compiled:
        if rule.path and len(rule.path) <= MAX_REGEX_PATH and "\\" not in rule.target and pattern.fullmatch(rule.path):
            report.add("error", [rule.id], f"regex rule {rule.id} redirects to {rule.target}, which it matches again")
    sources = {r.source for r in exact}
    targets = sorted({r.path for r in exact if r.path and r.path not in sources and len(r.path) <= MAX_REGEX_PATH})
    for index, path in enumerate(targets):
        if index % 200 == 0 and budget.spent():
            report.partial = True
            return
        for rule, pattern in compiled:
            if pattern.fullmatch(path):
                report.add("warning", [rule.id], f"target {path} of an exact rule is caught by regex rule {rule.id}")
                break


def check_redirects(*, site: int | None = None, regex: bool = True, max_seconds: float | None = None) -> CheckReport:
    """Check the enabled rules (of ``site`` and all sites, or every site); never raises for bad data."""
    budget = _Budget(max_seconds)
    report = CheckReport()
    exact, regex_rules = _load(site)
    report.rules = len(exact) + len(regex_rules)
    _check_stored(exact + regex_rules, report)
    _check_graph(exact, site, report)
    if regex and regex_rules:
        if budget.spent():
            report.partial = True
        else:
            _check_regex(exact, regex_rules, report, budget)
    return report
