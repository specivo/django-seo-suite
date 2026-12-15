"""Regex rules: compiling, the backtracking heuristic, and safe target expansion.

Python's ``re`` has no timeout, so a pattern that backtracks badly would hold a
worker for as long as it runs. A timeout engine (``regex`` with ``timeout=``,
or ``re2``) would need a new dependency, which the package does not take.
Instead, regex rules are off by default (``REDIRECTS_REGEX``), need their own
permission, are capped at :data:`MAX_PATTERN_LENGTH` characters, are only
tried on paths up to :data:`MAX_REGEX_PATH` characters, and are refused at save
time when :func:`pattern_problem` finds a shape that can backtrack:

- a variable repeat inside another repeat, fixed counts included (``(a+)+``,
  ``(\\w+\\s?)+``, ``(?:[^/]*){20}``);
- alternatives inside a repeat that may start alike (``(a|ab)*``);
- two wide repeats next to each other whose first characters overlap
  (``[^/]*[^/]*``, ``\\w+\\d*``, also with ``?`` parts between them);
- more than :data:`MAX_WIDE_REPEATS` wide repeats (``*``, ``+``, ``{n,}``, or a
  range wider than :data:`WIDE_SPAN`), whatever characters they match;
- narrow repeats (``?``, ``{1,4}``) and alternatives (``a|aa``) whose combinations
  exceed :data:`MAX_NARROW_PRODUCT` (:data:`MAX_NARROW_PRODUCT_WITH_WIDE` next to a wide repeat).

No variable repeat may sit inside a repeat that can run more than once, with
one exception: a path segment repeated a fixed small number of times,
``(?:/[^/]+){2}`` (one literal, then one repeat of a single class that excludes
it), which counts as that many wide repeats. ``(/[a-z]+)+`` is refused: write
the segments out.

With at most two wide repeats, the worst case is quadratic in the path length,
and the path is at most :data:`MAX_REGEX_PATH` characters. The heuristic is
conservative, not a proof.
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
#: Longest normalised path tested against regex rules; a longer path is no regex match.
MAX_REGEX_PATH = 512
#: A repeat whose range is wider than this (or unbounded) counts as wide.
WIDE_SPAN = 8
#: Wide repeats allowed in one pattern: two keep the worst case quadratic.
MAX_WIDE_REPEATS = 2
#: Largest product of (span + 1) over the narrow repeats, times the alternatives, of one pattern.
MAX_NARROW_PRODUCT = 1024
#: The same limit for a pattern that also has a wide repeat.
MAX_NARROW_PRODUCT_WITH_WIDE = 64

_MAXREPEAT = _sre_constants.MAXREPEAT
_REPEATS = {"MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"}
_GROUP_REF = re.compile(r"\\(?:g<([^>]*)>|([0-9]{1,2}))")
_DOT_SEGMENT = re.compile(r"(^|/)\.{1,2}(/|$)")
#: Characters the overlap test tries: printable ASCII plus a few others.
_PROBES = tuple(chr(c) for c in range(32, 127)) + ("\u00e9", "\u4e2d", "\u00a0")
_CATEGORY_TESTS = {
    "CATEGORY_DIGIT": str.isdigit,
    "CATEGORY_NOT_DIGIT": lambda c: not c.isdigit(),
    "CATEGORY_WORD": lambda c: c.isalnum() or c == "_",
    "CATEGORY_NOT_WORD": lambda c: not (c.isalnum() or c == "_"),
    "CATEGORY_SPACE": str.isspace,
    "CATEGORY_NOT_SPACE": lambda c: not c.isspace(),
}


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


def _sequences(items):
    """Every sequence of items: the pattern itself and each list below it."""
    yield items
    for item in items:
        for child in _children(_op(item), item[1]):
            yield from _sequences(child)


def _is_variable_repeat(item) -> bool:
    return _op(item) in _REPEATS and item[1][0] != item[1][1]


def _span(item) -> int:
    low, high = item[1][0], item[1][1]
    return _MAXREPEAT if high == _MAXREPEAT else high - low


# --- first characters (for the overlap test) -------------------------------------


def _set_test(members):
    tests = []
    negate = False
    for op, av in members:
        name = str(op)
        if name == "NEGATE":
            negate = True
        elif name == "LITERAL":
            tests.append(lambda c, av=av: ord(c) == av)
        elif name == "RANGE":
            tests.append(lambda c, av=av: av[0] <= ord(c) <= av[1])
        elif name == "CATEGORY":
            tests.append(_CATEGORY_TESTS.get(str(av), lambda c: True))
        else:
            tests.append(lambda c: True)  # unknown: assume it matches
    return lambda c: negate != any(test(c) for test in tests)


_LEAF_TESTS = {
    "LITERAL": lambda av: lambda c: ord(c) == av,
    "NOT_LITERAL": lambda av: lambda c: ord(c) != av,
    "ANY": lambda av: lambda c: c != "\n",
    "IN": _set_test,
}


def _first_chars(items) -> frozenset:
    """The probe characters a sub-pattern can start with (conservative: unknown means all)."""
    for item in items:
        op, av = _op(item), item[1]
        if op == "AT":
            continue
        leaf = _LEAF_TESTS.get(op)
        if leaf is not None:
            test = leaf(av)
            return frozenset(c for c in _PROBES if test(c))
        if op in _REPEATS:
            return _first_chars(av[2])
        children = _children(op, av)
        if not children:
            return frozenset(_PROBES)
        return frozenset().union(*(_first_chars(child) for child in children))
    return frozenset()


def _as_repeat(item):
    """``item`` as a variable repeat: itself, or a group around a single one (``([^/]*)``)."""
    if _is_variable_repeat(item):
        return item
    if _op(item) == "SUBPATTERN" and len(item[1][-1]) == 1:
        return _as_repeat(item[1][-1][0])
    return None


# --- the rules -----------------------------------------------------------------


def _branches_overlap(branches) -> bool:
    """``True`` unless every alternative starts with its own distinct literal."""
    firsts = []
    for branch in branches:
        if not branch or _op(branch[0]) != "LITERAL":
            return True
        firsts.append(branch[0][1])
    return len(set(firsts)) != len(firsts)


_SINGLE_CHAR = {"LITERAL", "NOT_LITERAL", "ANY", "IN"}


def _segment_shape(item) -> bool:
    """``(?:/[^/]+){n}``: a group whose body is one literal and one repeat of a single
    character class that excludes it. The only shape allowed to hold a variable repeat
    inside a repeat; it counts as ``n`` wide repeats (see :func:`_segment_weight`)."""
    body = item[1][2]
    while len(body) == 1 and _op(body[0]) == "SUBPATTERN":
        body = body[0][1][-1]
    if len(body) != 2 or _op(body[0]) != "LITERAL" or not _is_variable_repeat(body[1]):
        return False
    inner = body[1][1][2]
    return len(inner) == 1 and _op(inner[0]) in _SINGLE_CHAR and chr(body[0][1]) not in _first_chars(inner)


def _segment_weight(parsed) -> int:
    """Extra wide repeats the segment shapes add: their inner repeat runs ``n`` times, not once."""
    return sum(item[1][1] - 1 for item in _walk(parsed) if _op(item) in _REPEATS and _segment_shape(item))


def _repeat_problem(item) -> str | None:
    if item[1][1] <= 1:
        return None
    if _segment_shape(item):
        if item[1][1] == _MAXREPEAT or item[1][1] > MAX_WIDE_REPEATS:
            return _("repeat a path segment at most %(count)s times, as in (?:/[^/]+){2}") % {"count": MAX_WIDE_REPEATS}
        return None
    for inner in _walk(item[1][2]):
        if _is_variable_repeat(inner):
            return _("a repeated group contains another variable repeat, as in (a+)+")
        if _op(inner) == "BRANCH" and _branches_overlap(inner[1][1]):
            return _("a repeated group contains alternatives that may start alike, as in (a|ab)*")
    return None


def _adjacent_problem(parsed) -> str | None:
    """Two wide repeats with only anchors or narrow repeats between them, able to start alike.

    A narrow repeat (``?``, ``{1,3}``) next to a wide one multiplies the work by
    at most ``WIDE_SPAN + 1``, which :func:`_size_problem` bounds; it does not
    separate two wide repeats either, since it can match nothing.
    """
    if any(_sequence_overlaps(sequence) for sequence in _sequences(parsed)):
        return _("two repeats in a row can match the same characters, as in [^/]*[^/]*")
    return None


def _sequence_overlaps(sequence) -> bool:
    previous = None
    for item in sequence:
        current = None if _op(item) == "AT" else _as_repeat(item)
        if _op(item) == "AT" or (current is not None and _span(current) <= WIDE_SPAN):
            continue  # anchors and narrow repeats do not separate wide ones
        if current is not None and previous is not None:
            if _first_chars(previous[1][2]) & _first_chars(current[1][2]):
                return True
        previous = current
    return False


def _alternatives(parsed) -> int:
    """How many ways the alternations outside repeats can combine."""
    product = 1
    for item in _walk(parsed):
        if _op(item) == "BRANCH":
            product *= max(1, len(item[1][1]))
        elif _op(item) == "GROUPREF_EXISTS":
            product *= 2
    return product


def _size_problem(repeats, alternatives: int = 1, extra_wide: int = 0) -> str | None:
    wide = [item for item in repeats if _span(item) > WIDE_SPAN]
    if len(wide) + extra_wide > MAX_WIDE_REPEATS:
        return _(
            "more than %(count)s open-ended repeats (*, +, {n,} or a range wider than %(span)s); "
            "match fixed parts literally or use bounded ranges"
        ) % {"count": MAX_WIDE_REPEATS, "span": WIDE_SPAN}
    product = alternatives
    for item in repeats:
        if _span(item) <= WIDE_SPAN:
            product *= _span(item) + 1
    # Every combination of the narrow parts can be retried at every split of the wide ones.
    limit = MAX_NARROW_PRODUCT_WITH_WIDE if wide else MAX_NARROW_PRODUCT
    if product > limit:
        return _("too many optional or ranged parts (?, {m,n}) in one pattern")
    return None


def _structure_problem(parsed) -> str | None:
    # Every repeat that can run more than once is checked, fixed counts included:
    # (?:[^/]*){20} multiplies the backtracking as much as (?:[^/]*)+ does.
    for item in _walk(parsed):
        if _op(item) in _REPEATS:
            problem = _repeat_problem(item)
            if problem:
                return problem
    repeats = [item for item in _walk(parsed) if _is_variable_repeat(item)]
    return _adjacent_problem(parsed) or _size_problem(repeats, _alternatives(parsed), _segment_weight(parsed))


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
    if number is not None and number.startswith("0"):
        return _("\\0 is an octal escape, not a group; use \\g<0> for the whole match")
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
    path can never choose the host; an internal target must start with a fixed
    segment (``/new/\\1``, not ``/\\1``).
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
    if refs and refs[0].start() == 1 and target.startswith("/"):
        # "/\1" with a group that starts with "/" expands to "//host": refused per request
        return _("a group may not follow the leading '/' directly; start the target with a fixed segment")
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


@lru_cache(maxsize=1024)
def safe_pattern(pattern: str) -> re.Pattern | None:
    """The compiled pattern if the current heuristic accepts it, else ``None``.

    Stored rows are checked again here: rows written by ``bulk_create`` or saved
    under an older, looser heuristic must not run on visitor paths either.
    """
    return None if pattern_problem(pattern) else compile_pattern(pattern)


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

        if _DOT_SEGMENT.search(urlsplit(expanded).path):
            return None  # /new/../../x would leave the path the rule author wrote
        return expanded if url_has_allowed_host_and_scheme(expanded, allowed_hosts=None) else None
    template = urlsplit(_GROUP_REF.sub("", target))
    result = urlsplit(expanded)
    if (result.scheme, result.netloc) != (template.scheme, template.netloc):
        return None
    return expanded
