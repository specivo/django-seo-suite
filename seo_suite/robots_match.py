"""A small robots.txt parser and matcher that follows RFC 9309 (Robots Exclusion Protocol).

Pure functions, no Django and no I/O, so every part of the package that needs to read a
robots.txt (the AI crawler presets, link checking, ``seo_check``) uses the same rules::

    from seo_suite.robots_match import is_allowed

    is_allowed("User-agent: *\\nDisallow: /private/\\n", "ExampleBot", "/private/page")  # False

What the RFC asks for, and where this module does it:

- Records are ``key: value`` lines; keys are case-insensitive, ``#`` starts a comment,
  lines that are not records are ignored (:func:`records`).
- A group is one or more ``user-agent`` lines followed by rules; it ends at the next
  ``user-agent`` line after a rule. Rules before the first ``user-agent`` line belong to
  no group and are ignored. Other records (``sitemap``, ``crawl-delay``) neither start
  nor end a group (:func:`parse`).
- A crawler matches a group by its product token, case-insensitively. All groups that
  name it are combined; when none does, the ``*`` groups are used; when there is none
  of those either, everything is allowed (:func:`groups_for`).
- The most specific rule wins: the longest matching path, counted in octets; ``allow``
  wins a tie. ``*`` matches any sequence of characters and a final ``$`` anchors the end.
  A rule with an empty path matches nothing. ``/robots.txt`` is always allowed
  (:func:`is_allowed`).
- Paths are compared in one canonical form: characters outside US-ASCII are UTF-8
  percent-encoded, percent-encoded unreserved characters are decoded, and other
  escapes are upper-cased (:func:`normalise_path`).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from functools import lru_cache

__all__ = [
    "Group",
    "Record",
    "Rule",
    "groups_for",
    "is_allowed",
    "normalise_path",
    "parse",
    "path_matches",
    "records",
    "user_agent_matches",
]

_USER_AGENT = "user-agent"
_RULE_KEYS = frozenset({"allow", "disallow"})
_UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
_ESCAPE = re.compile(r"%([0-9A-Fa-f]{2})")
# RFC 9309 ends lines with CR, LF or CRLF only (str.splitlines() also splits on \x85, \u2028, ...).
_EOL = re.compile(r"\r\n|\r|\n")
_PRODUCT = re.compile(r"[A-Za-z0-9._-]+")


@dataclass(frozen=True)
class Record:
    """One ``key: value`` line. ``key`` is lower-cased; ``line`` counts from 1."""

    line: int
    key: str
    value: str


@dataclass(frozen=True)
class Rule:
    """An ``allow`` or ``disallow`` rule of a group; ``path`` is as written (comment removed)."""

    allow: bool
    path: str
    line: int = 0


@dataclass(frozen=True)
class Group:
    """The ``user-agent`` values of a group (as written) and its rules, in file order."""

    user_agents: tuple[str, ...]
    rules: tuple[Rule, ...]
    line: int = 0


def records(text: str) -> Iterator[Record]:
    """Yield the ``key: value`` records of a robots.txt body, comments and blank lines removed.

    Accepts LF, CRLF and CR line endings and a leading byte order mark.
    """
    for number, raw in enumerate(_EOL.split(text.lstrip("\ufeff")), start=1):
        line = raw.split("#", 1)[0]
        key, colon, value = line.partition(":")
        key = key.strip().lower()
        if not colon or not key:
            continue
        yield Record(number, key, value.strip())


def parse(text: str) -> tuple[Group, ...]:
    """Split a robots.txt body into its groups (RFC 9309, section 2.1)."""
    groups: list[Group] = []
    agents: list[str] = []
    rules: list[Rule] = []
    start = 0
    for record in records(text):
        if record.key == _USER_AGENT:
            if rules:  # a user-agent line after rules starts the next group
                groups.append(Group(tuple(agents), tuple(rules), start))
                agents, rules = [], []
            if not agents:
                start = record.line
            agents.append(record.value)
        elif record.key in _RULE_KEYS and agents:
            rules.append(Rule(record.key == "allow", record.value, record.line))
    if agents:
        groups.append(Group(tuple(agents), tuple(rules), start))
    return tuple(groups)


def user_agent_matches(value: str, token: str) -> bool:
    """Whether a ``user-agent`` line's value names the crawler with product token ``token``.

    Case-insensitive. Only the leading product token of the value counts, so a version
    (``ExampleBot/2.1``, ``ExampleBot 2.1``) is ignored, as crawlers in practice do.
    ``*`` is not a match here: :func:`groups_for` handles it.
    """
    match = _PRODUCT.match(value.strip())
    return bool(match) and match.group(0).lower() == token.strip().lower()


def groups_for(groups: Iterable[Group], token: str) -> tuple[Group, ...]:
    """The groups that apply to the crawler ``token``: the ones naming it, else the ``*`` ones."""
    groups = tuple(groups)
    named = tuple(group for group in groups if any(user_agent_matches(ua, token) for ua in group.user_agents))
    if named:
        return named
    return tuple(group for group in groups if any(ua.strip() == "*" for ua in group.user_agents))


def normalise_path(path: str) -> str:
    """The form in which paths and patterns are compared (RFC 9309, section 2.2.2).

    Non-ASCII characters become UTF-8 percent escapes, escapes of unreserved characters
    are decoded (``%7E`` is ``~``) and the remaining escapes are upper-cased.
    """
    encoded = "".join(char if ord(char) < 128 else "".join(f"%{b:02X}" for b in char.encode()) for char in path)

    def _decode(match: re.Match) -> str:
        char = chr(int(match.group(1), 16))
        return char if char in _UNRESERVED else f"%{match.group(1).upper()}"

    return _ESCAPE.sub(_decode, encoded)


@lru_cache(maxsize=1024)
def _compiled(pattern: str) -> tuple[tuple[str, ...], bool, int]:
    """A pattern as written, normalised and split at ``*``.

    Returns the pieces, whether a final ``$`` anchors it, and its specificity: the octets
    of the normalised pattern (section 2.2.2, "most specific match").
    """
    pattern = normalise_path(pattern)
    specificity = len(pattern.encode())
    anchored = pattern.endswith("$")
    if anchored:
        pattern = pattern[:-1]
    return tuple(pattern.split("*")), anchored, specificity


def _request_path(path: str) -> str:
    """``path`` checked and normalised once: ``""`` is ``/``; anything else must start with ``/``."""
    path = path or "/"
    if path.startswith("?"):  # a bare host with a query (urlsplit gives path "")
        path = "/" + path
    if not path.startswith("/"):
        raise ValueError(f"expected a URL path starting with '/', not {path!r}")
    return normalise_path(path)


def path_matches(pattern: str, path: str) -> bool:
    """Whether a rule's path pattern matches ``path`` (both as written; normalised here).

    The pattern matches a prefix of the path unless it ends with ``$``. Linear in the
    length of the path for each ``*``: no regular expression, so no backtracking blow-up.
    """
    return _matches(pattern, normalise_path(path))


def _matches(pattern: str, path: str) -> bool:
    """:func:`path_matches` for a path that is already normalised."""
    if not pattern:
        return False
    pieces, anchored, _ = _compiled(pattern)
    first, *rest = pieces
    if not path.startswith(first):
        return False
    if not rest:
        return path == first if anchored else True
    position = len(first)
    *middle, last = rest
    for piece in middle:
        found = path.find(piece, position)
        if found < 0:
            return False
        position = found + len(piece)
    if anchored:
        return path.endswith(last) and len(path) - len(last) >= position
    return path.find(last, position) >= 0


def is_allowed(robots_txt: str | Iterable[Group], token: str, path: str) -> bool:
    """Whether the crawler ``token`` may fetch ``path`` under ``robots_txt`` (text or parsed groups).

    ``path`` is the path and query of the URL, starting with ``/`` (``""``, the path of a
    bare host, means ``/``); anything else raises ``ValueError``. Equal-length ``allow``
    and ``disallow`` matches resolve to allowed. Parse the file once with :func:`parse`
    and pass the groups when checking many paths.
    """
    path = _request_path(path)
    if path.split("?", 1)[0] == "/robots.txt":
        return True
    groups = parse(robots_txt) if isinstance(robots_txt, str) else robots_txt
    best: Rule | None = None
    best_length = -1
    for group in groups_for(groups, token):
        for rule in group.rules:
            if not _matches(rule.path, path):
                continue
            length = _compiled(rule.path)[2]
            if length > best_length or (length == best_length and rule.allow):
                best, best_length = rule, length
    return best is None or best.allow
