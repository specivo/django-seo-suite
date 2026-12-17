"""``X-Robots-Tag`` values and the compiled ``ROBOTS_HEADER_RULES`` (internal).

Every value that goes into the header passes :func:`header_value`, which accepts
a robots string, a dict or a :class:`~seo_suite.robots.RobotsDirectives` and
either returns a normalised, printable-ASCII string or raises. The view
decorator calls it when the view module is imported, the rules are checked when
they are compiled and by system check ``seo_suite.E032``, so a bad value is
reported at start-up, never sent.

A string aimed at one crawler (``"googlebot: noindex"``) is kept as written,
token by token, with each directive part normalised: in a header the prefix
selects the crawler, so parsing it into :class:`RobotsDirectives` (which has no
per-crawler directives) would change its meaning.

Nothing in this module is public; the public names are
``seo_suite.decorators.x_robots_tag``, ``seo_suite.decorators.set_robots_header``
and the two settings.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Any

from django.core.exceptions import ValidationError
from django.utils.functional import Promise

from .conf import get_settings
from .robots import _KNOWN_NAMES, RobotsDirectives, _crawler_scoped, _split

logger = logging.getLogger("seo_suite")

HEADER = "X-Robots-Tag"

#: Longest header value accepted (a robots value is a few dozen characters).
MAX_LENGTH = 512

_PRINTABLE = re.compile(r"^[\x20-\x7e]+$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_USER_AGENT = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_MEDIA_TYPE = re.compile(r"^[a-z0-9!#$&^_.+-]+/([a-z0-9!#$&^_.+-]+|\*)$")
_RULE_KEYS = frozenset({"pattern", "robots", "content_types"})


# ------------------------------------------------------------------- values
def header_value(value: Any) -> str:
    """The ``X-Robots-Tag`` value for a robots value.

    ``value`` is a string, a dict or a :class:`RobotsDirectives`. Raises
    ``TypeError`` for any other type and ``ValueError`` for a value that is
    empty, malformed, not printable ASCII or longer than :data:`MAX_LENGTH`.
    """
    if isinstance(value, Promise):
        value = str(value)
    if _has_control(value):
        raise ValueError("A robots header value cannot contain control characters (CR, LF, tab...).")
    if isinstance(value, str) and _crawler_scoped(value):
        text = _scoped_text(value)
    else:
        text = _directives_text(RobotsDirectives.from_value(value))
    if len(text) > MAX_LENGTH or not _PRINTABLE.fullmatch(text):
        raise ValueError(f"Robots header value {text[:80]!r} is too long or not printable ASCII.")
    return text


def _has_control(value: Any) -> bool:
    """Whether a string, or a string inside a dict, has a control character.

    The parser drops such tokens silently; here they are refused, so that a value
    with a line break never turns into a shorter header without anyone noticing.
    """
    if isinstance(value, RobotsDirectives) or value is None or isinstance(value, (bool, int)):
        return False  # a RobotsDirectives refuses control characters itself
    if isinstance(value, Mapping):
        return any(_has_control(item) for pair in value.items() for item in pair)
    if isinstance(value, (list, tuple, set, frozenset)):
        return any(_has_control(item) for item in value)
    return bool(_CONTROL.search(str(value)))  # strings, lazy strings, dates, any object


def _directives_text(directives: RobotsDirectives) -> str:
    scoped = [token for token in directives.extras if _crawler_scoped(token)]
    if scoped:
        # In a header ``x:y`` reads as "directive y for crawler x", and re-scopes the
        # tokens after it. A crawler-scoped value must be written as a string.
        raise ValueError(
            f"{', '.join(scoped)} would read as a crawler prefix in a header; "
            "write a value for one crawler as a string, e.g. 'googlebot: noindex'."
        )
    try:
        directives.validate()
    except ValidationError as exc:
        raise ValueError("; ".join(exc.messages)) from exc
    if directives.unknown:
        # A typo ("noidex") would be sent and do nothing. Known but ineffective
        # directives (noarchive...) are still accepted.
        raise ValueError(f"Unknown robots directive(s): {', '.join(directives.unknown)}.")
    text = directives.serialise(header_safe=True)
    if not text:
        raise ValueError("A robots header value needs at least one directive.")
    return text


def _scoped_text(text: str) -> str:
    """``"googlebot: noindex, nofollow"`` -> the same, each directive normalised."""
    tokens = [_scoped_token(token) for token in _scoped_tokens(text)]
    if not tokens:
        raise ValueError("A robots header value needs at least one directive.")
    return ", ".join(tokens)


def _scoped_tokens(text: str) -> list[str]:
    """Comma-separated tokens; an RFC 850 date (``Friday, 25-Jun-10 ...``) stays in one token."""
    parts = [part.strip() for part in text.split(",")]
    tokens: list[str] = []
    i = 0
    while i < len(parts):
        token = parts[i]
        if i + 1 < len(parts):
            agent, sep, rest = token.partition(":")
            body = rest if sep and agent.strip().lower() not in _KNOWN_NAMES else token
            if len(_split(f"{body}, {parts[i + 1]}")) == 1:  # the parser joined a weekday date
                token, i = f"{token}, {parts[i + 1]}", i + 1
        if token:
            tokens.append(token)
        i += 1
    return tokens


def _scoped_token(token: str) -> str:
    agent, sep, rest = token.partition(":")
    agent = agent.strip()
    if not sep or agent.lower() in _KNOWN_NAMES:
        return _plain_text(token)
    if not _USER_AGENT.fullmatch(agent):
        raise ValueError(f"{agent!r} is not a valid crawler name in a robots header value.")
    return f"{agent}: {_plain_text(rest)}"


def _plain_text(text: str) -> str:
    """One directive (no crawler prefix), normalised; raises when malformed."""
    if _crawler_scoped(text):
        raise ValueError(f"{text.strip()!r} has more than one crawler prefix.")
    return _directives_text(RobotsDirectives.parse(text))


def metadata_header_value(robots: Any) -> str | None:
    """The header for a page's resolved ``robots``, or ``None`` when it says nothing new.

    ``None`` for an empty value and for a value that only says ``index`` and/or
    ``follow`` (the default every crawler assumes). Extras that would read as a
    crawler prefix in a header (an unknown ``name:value`` token) and extras that
    are not header-safe are left out. Never raises.
    """
    if isinstance(robots, str):
        return _metadata_header_cached(robots)
    try:
        return _metadata_header(RobotsDirectives.from_value(robots))
    except Exception:  # noqa: BLE001 - a bad value set by a receiver must not break the page
        logger.exception("Ignoring robots value %r for the X-Robots-Tag header", robots)
        return None


@lru_cache(maxsize=256)
def _metadata_header_cached(robots: str) -> str | None:
    return _metadata_header(RobotsDirectives.parse(robots))


def _metadata_header(directives: RobotsDirectives) -> str | None:
    kept = tuple(token for token in directives.extras if not _crawler_scoped(token))
    directives = replace(directives, extras=kept) if kept != directives.extras else directives
    rest = replace(
        directives,
        index=None if directives.index else directives.index,
        follow=None if directives.follow else directives.follow,
    )
    if not rest.serialise(header_safe=True):
        return None
    text = directives.serialise(header_safe=True)
    return text if len(text) <= MAX_LENGTH and _PRINTABLE.fullmatch(text) else None


# -------------------------------------------------------------------- rules
@dataclass(frozen=True)
class HeaderRule:
    """One compiled entry of ``ROBOTS_HEADER_RULES``."""

    pattern: re.Pattern
    value: str
    content_types: frozenset[str] = frozenset()  # exact media types; empty = any
    type_prefixes: tuple[str, ...] = ()  # "image/" for "image/*"

    @property
    def narrowed(self) -> bool:
        return bool(self.content_types or self.type_prefixes)

    def matches_type(self, media_type: str) -> bool:
        if not self.narrowed:
            return True
        return media_type in self.content_types or media_type.startswith(self.type_prefixes)


def media_type(response) -> str:
    """The response's media type, lower-cased, without parameters (``"text/html"``)."""
    return response.get("Content-Type", "").partition(";")[0].strip().lower()


def rule_errors(rule: Any) -> list[str]:
    """Why one rule cannot be used; an empty list when it can."""
    if not isinstance(rule, Mapping):
        return [f"a rule must be a dict, not {type(rule).__name__}"]
    errors = [f"unknown key {key!r}" for key in rule if key not in _RULE_KEYS]
    errors.extend(_pattern_errors(rule.get("pattern")))
    errors.extend(_robots_errors(rule.get("robots")))
    errors.extend(_content_type_errors(rule.get("content_types")))
    return errors


def _pattern_errors(pattern: Any) -> list[str]:
    if not isinstance(pattern, str) or not pattern:
        return ["'pattern' must be a non-empty string (a regular expression)"]
    try:
        re.compile(pattern)
    except re.error as exc:
        return [f"'pattern' {pattern!r} is not a valid regular expression ({exc})"]
    return []


def _robots_errors(value: Any) -> list[str]:
    try:
        header_value(value)
    except Exception as exc:  # noqa: BLE001 - any failure (even a broken __str__) makes the rule unusable
        return [f"'robots' {value!r} cannot be sent as a header ({exc})"]
    return []


def _content_type_errors(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str) or not isinstance(value, (list, tuple, set, frozenset)) or not value:
        return ["'content_types' must be a non-empty list of media types such as 'application/pdf'"]
    return [
        f"'content_types' entry {entry!r} is not a media type ('type/subtype' or 'type/*')"
        for entry in value
        if not isinstance(entry, str) or not _MEDIA_TYPE.fullmatch(entry.strip().lower())
    ]


def _compile(rule: Mapping) -> HeaderRule:
    types = {entry.strip().lower() for entry in rule.get("content_types") or ()}
    return HeaderRule(
        pattern=re.compile(rule["pattern"]),
        value=header_value(rule["robots"]),
        content_types=frozenset(entry for entry in types if not entry.endswith("/*")),
        type_prefixes=tuple(sorted(entry[:-1] for entry in types if entry.endswith("/*"))),
    )


def compile_rules(raw: Any) -> tuple[HeaderRule, ...]:
    """The usable rules of ``raw``; each unusable one is logged and skipped (``E032`` reports it)."""
    if not raw:
        return ()
    if not isinstance(raw, (list, tuple)):
        logger.error("SEO_SUITE['ROBOTS_HEADER_RULES'] is not a list; no header rule applies.")
        return ()
    compiled: list[HeaderRule] = []
    for position, rule in enumerate(raw):
        errors = rule_errors(rule)
        if errors:
            logger.error("Skipping ROBOTS_HEADER_RULES[%d]: %s", position, "; ".join(errors))
            continue
        compiled.append(_compile(rule))
    return tuple(compiled)


# (the raw setting object, its compiled rules). The merged settings are rebuilt on
# ``setting_changed``, so a new object means new rules; holding the old object keeps
# its id from being reused.
_compiled: tuple[Any, tuple[HeaderRule, ...]] = (None, ())


def get_rules() -> tuple[HeaderRule, ...]:
    """The compiled ``ROBOTS_HEADER_RULES``, compiled once per settings load."""
    global _compiled
    raw = get_settings()["ROBOTS_HEADER_RULES"]
    source, rules = _compiled
    if source is raw:
        return rules
    rules = compile_rules(raw)
    _compiled = (raw, rules)
    return rules
