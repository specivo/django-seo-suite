"""Regex rules: compiling, the backtracking heuristic, and safe target expansion.

Python's ``re`` has no timeout, so a pattern that backtracks badly would hold a
worker for as long as it runs. Regex rules are therefore off by default
(``REDIRECTS_REGEX``), need their own permission, are capped at
:data:`MAX_PATTERN_LENGTH` characters, are only tried on paths up to
:data:`~seo_suite.contrib.redirects.normalise.MAX_LENGTH` characters, and are
refused at save time when :func:`pattern_problem` finds a shape known to
backtrack: a variable-length repeat inside another repeat (``(a+)+``), an
alternation inside a repeat whose branches may start alike (``(a|ab)*``), or
more than :data:`MAX_WILDCARDS` unbounded repeats that can each match ``/``
(``.*/.*/.*``). The heuristic is conservative, not a proof.
"""

from __future__ import annotations

import re
from functools import lru_cache
from urllib.parse import urlsplit

from django.utils.translation import gettext as _

from .normalise import TARGET_EXTERNAL, TARGET_INTERNAL, target_kind

try:  # Python 3.11+
    from re import _constants as _sre_constants
    from re import _parser as _sre_parse
except ImportError:  # pragma: no cover - Python 3.10
    import sre_constants as _sre_constants
    import sre_parse as _sre_parse

MAX_PATTERN_LENGTH = 200
#: Unbounded repeats that can match ``/``; three make matching cubic in the path length.
MAX_WILDCARDS = 2

_MAXREPEAT = _sre_constants.MAXREPEAT
_REPEATS = {"MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"}
_SLASH = ord("/")
_SLASH_CATEGORIES = {"CATEGORY_NOT_DIGIT", "CATEGORY_NOT_WORD", "CATEGORY_NOT_SPACE"}
_GROUP_REF = re.compile(r"\\(?:g<([^>]*)>|([0-9]{1,2}))")


def _op(item) -> str:
    return str(item[0])


_CHILDREN = {
    "SUBPATTERN": lambda av: [av[-1]],
    "MAX_REPEAT": lambda av: [av[2]],
    "MIN_REPEAT": lambda av: [av[2]],
    "POSSESSIVE_REPEAT": lambda av: [av[2]],
    "BRANCH": lambda av: list(av[1]),
    "ATOMIC_GROUP": lambda av: [av],
    "ASSERT": lambda av: [av[1]],
    "ASSERT_NOT": lambda av: [av[1]],
    "GROUPREF_EXISTS": lambda av: [branch for branch in av[1:] if branch is not None],
}


def _children(op: str, av) -> list:
    """The sub-pattern lists below one parsed item."""
    get = _CHILDREN.get(op)
    return get(av) if get else []


def _walk(items):
    """Every parsed item, depth first."""
    for item in items:
        yield item
        for child in _children(_op(item), item[1]):
            yield from _walk(child)


def _is_variable_repeat(item) -> bool:
    return _op(item) in _REPEATS and item[1][0] != item[1][1]


def _is_unbounded(item) -> bool:
    return _op(item) in _REPEATS and item[1][1] == _MAXREPEAT


def _set_matches_slash(members) -> bool:
    negate = any(str(op) == "NEGATE" for op, _av in members)
    hit = False
    for op, av in members:
        name = str(op)
        if name == "LITERAL" and av == _SLASH:
            hit = True
        elif name == "RANGE" and av[0] <= _SLASH <= av[1]:
            hit = True
        elif name == "CATEGORY" and str(av) in _SLASH_CATEGORIES:
            hit = True
    return not hit if negate else hit


_LEAF_SLASH = {
    "LITERAL": lambda av: av == _SLASH,
    "NOT_LITERAL": lambda av: av != _SLASH,
    "ANY": lambda av: True,
    "IN": _set_matches_slash,
    "AT": lambda av: False,
    "GROUPREF": lambda av: False,
}


def _item_matches_slash(item) -> bool:
    op, av = _op(item), item[1]
    leaf = _LEAF_SLASH.get(op)
    if leaf is not None:
        return leaf(av)
    children = _children(op, av)
    return not children or any(_can_match_slash(child) for child in children)


def _can_match_slash(items) -> bool:
    """Whether a parsed sub-pattern may consume a ``/`` (conservative: unknown means yes)."""
    return any(_item_matches_slash(item) for item in items)


def _branches_overlap(branches) -> bool:
    """``True`` unless every alternative starts with its own distinct literal."""
    firsts = []
    for branch in branches:
        if not branch or _op(branch[0]) != "LITERAL":
            return True
        firsts.append(branch[0][1])
    return len(set(firsts)) != len(firsts)


def _repeat_problem(item) -> str | None:
    if item[1][1] <= 1:
        return None
    body = item[1][2]
    for inner in _walk(body):
        if _is_variable_repeat(inner):
            return _("a repeated group contains another variable repeat, as in (a+)+")
        if _op(inner) == "BRANCH" and _branches_overlap(inner[1][1]):
            return _("a repeated group contains alternatives that may start alike, as in (a|ab)*")
    return None


def _structure_problem(parsed) -> str | None:
    wildcards = 0
    for item in _walk(parsed):
        if _op(item) not in _REPEATS:
            continue
        problem = _repeat_problem(item)
        if problem:
            return problem
        if _is_unbounded(item) and _can_match_slash(item[1][2]):
            wildcards += 1
    if wildcards > MAX_WILDCARDS:
        return _("more than %(count)s unbounded repeats can match '/'; use [^/]* or [^/]+ instead of .*") % {
            "count": MAX_WILDCARDS
        }
    return None


def pattern_problem(pattern: str) -> str | None:
    """Why ``pattern`` may not be saved as a regex rule, or ``None`` when it may."""
    if not pattern:
        return _("the pattern is empty")
    if len(pattern) > MAX_PATTERN_LENGTH:
        return _("the pattern is longer than %(max)s characters") % {"max": MAX_PATTERN_LENGTH}
    try:
        re.compile(pattern)
        parsed = _sre_parse.parse(pattern)
    except (re.error, RecursionError, OverflowError) as exc:
        return _("the pattern does not compile: %(error)s") % {"error": exc}
    return _structure_problem(parsed)


def _reference_problem(compiled: re.Pattern, ref: re.Match) -> str | None:
    name, number = ref.group(1), ref.group(2)
    if name is not None and not name.isdigit():
        if name in compiled.groupindex:
            return None
        return _("the target refers to the unknown group %(group)s") % {"group": name}
    index = int(name if name is not None else number)
    if index <= compiled.groups:
        return None
    return _("the target refers to group %(group)s, but the pattern has %(count)s") % {
        "group": index,
        "count": compiled.groups,
    }


def _host_problem(target: str, first: int) -> str | None:
    """In an external target a reference must follow the host and a ``/`` (or ``?``, ``#``)."""
    if target.startswith("/"):
        return None
    prefix = urlsplit(target[:first])
    if prefix.netloc and (prefix.path.startswith("/") or prefix.query or prefix.fragment):
        return None
    return _("in an external target, group references must come after the host and a '/'")


def template_problem(pattern: str, target: str) -> str | None:
    """Why ``target`` is not a valid expansion template for ``pattern``, or ``None``.

    Group references (``\\1``, ``\\g<name>``) must exist in the pattern. In an
    external target they may only follow the host and a ``/``, so a visitor's
    path can never choose the host.
    """
    try:
        compiled = re.compile(pattern)
    except re.error:
        return None  # reported by pattern_problem
    refs = list(_GROUP_REF.finditer(target))
    for ref in refs:
        problem = _reference_problem(compiled, ref)
        if problem:
            return problem
    return _host_problem(target, refs[0].start()) if refs else None


def template_kind(target: str) -> str:
    """The target kind of an expansion template, group references read as plain text."""
    return target_kind(_GROUP_REF.sub("x", target))


@lru_cache(maxsize=1024)
def compile_pattern(pattern: str) -> re.Pattern | None:
    """The compiled pattern, or ``None`` if it fails to compile (memoised per process)."""
    try:
        return re.compile(pattern)
    except (re.error, RecursionError, OverflowError):
        return None


def expand_target(found: re.Match, target: str) -> str | None:
    """Expand ``target`` with the groups of ``found``; ``None`` when the result is unsafe.

    The result must keep the kind of the template: an internal target still
    starts with a single ``/`` (so ``/(.*)`` → ``/\\1`` cannot turn
    ``//evil.example`` into another host), and an external target keeps its
    scheme and host. Control characters are never allowed.
    """
    try:
        expanded = found.expand(target)
    except (re.error, IndexError):
        return None
    kind = template_kind(target)
    if kind not in (TARGET_INTERNAL, TARGET_EXTERNAL) or target_kind(expanded) != kind:
        return None
    if kind == TARGET_INTERNAL:
        from django.utils.http import url_has_allowed_host_and_scheme

        return expanded if url_has_allowed_host_and_scheme(expanded, allowed_hosts=None) else None
    template = urlsplit(_GROUP_REF.sub("", target))
    result = urlsplit(expanded)
    if (result.scheme, result.netloc) != (template.scheme, template.netloc):
        return None
    return expanded
