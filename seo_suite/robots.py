"""Structured robots directives: parse, normalise, combine, serialise and validate.

A robots value (the ``content`` of ``<meta name="robots">``, later the
``X-Robots-Tag`` header) is a comma-separated list of directives.
:class:`RobotsDirectives` is the typed form of such a value::

    >>> RobotsDirectives.parse("NoIndex , follow, max-snippet:50")
    RobotsDirectives(index=False, follow=True, ..., max_snippet=50, ...)
    >>> str(RobotsDirectives(index=False, follow=False))
    'noindex, nofollow'

Parsing rules
-------------

* Split on commas, strip, lower-case the name; split name and value at the
  first ``:`` (so ``unavailable_after`` values keep their colons).
* ``none`` means ``noindex, nofollow``; ``all`` means ``index, follow``.
* Conflicts resolve to the more restrictive value, as Google does:
  ``index`` + ``noindex`` gives ``noindex``; two ``max-snippet`` or
  ``max-video-preview`` values give the smaller (``-1``, no limit, counts as the
  largest); ``max-image-preview`` takes the lowest of ``none < standard < large``;
  two ``unavailable_after`` dates give the earlier.
* ``unavailable_after`` is read from ISO 8601, RFC 822 and RFC 850. A date with
  no time zone is taken as UTC. It is written out as ISO 8601.
* Parsing never raises. A malformed token (``max-snippet:abc``) is kept in
  ``extras`` and logged once at ``DEBUG`` on the ``seo_suite`` logger. Strict
  checking is :meth:`RobotsDirectives.validate`, used by forms and system checks.

Serialisation writes the directives in one fixed order with ``", "`` between them
(``","`` with ``compact=True``, the form stored in database columns).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, fields, replace
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache
from typing import Any

from django.core.exceptions import ValidationError
from django.utils.dateparse import parse_date, parse_datetime
from django.utils.functional import Promise
from django.utils.translation import gettext

logger = logging.getLogger("seo_suite")

__all__ = ["RobotsDirectives", "is_noindex"]

#: Flag directives modelled as boolean attributes (token == attribute name).
_FLAGS = ("nosnippet", "noimageindex", "notranslate", "indexifembedded")

# ``max-image-preview`` values, least to most permissive.
_IMAGE_PREVIEW_VALUES = ("none", "standard", "large")

# Accepted, but documented by Google as having no effect (``noarchive`` and
#: ``nocache`` still mean something to Bing; ``noodp`` and ``noydir`` are retired
#: everywhere).
_INEFFECTIVE = frozenset({"noarchive", "nocache", "noodp", "noydir", "nositelinkssearchbox"})

# Names that parse into an attribute; a token with one of these names that ends up
# in ``extras`` is malformed (``max-snippet:abc``, ``noindex:yes``).
_MODELLED = frozenset(
    {"index", "noindex", "follow", "nofollow", "all", "none", "max-snippet", "max-image-preview"}
    | {"max-video-preview", "unavailable_after", *_FLAGS}
)

# Every directive name the package knows: modelled ones and the ineffective ones.
_KNOWN_NAMES = _MODELLED | _INEFFECTIVE

# What an extra must look like to pass ``validate()``: ASCII, no comma, short value.
_SAFE_EXTRA = re.compile(r"^[a-z0-9_-]+(:[\x20-\x2b\x2d-\x7e]{0,64})?$")  # printable ASCII, no comma

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


@dataclass(frozen=True, kw_only=True)
class RobotsDirectives:
    """One robots value, parsed. Immutable and hashable.

    ``index`` and ``follow`` are ``None`` when the value does not state them.
    ``extras`` holds every other token (lower-cased name, value kept as given)
    in input order: ineffective ones such as ``noarchive``, unknown ones, and
    malformed ones. Their order is part of the value (two values with the same
    extras in another order are not equal), as it is of the output.

    Every argument is keyword-only. Building a value directly checks types
    (``TypeError``/``ValueError``); parsing never raises.
    """

    index: bool | None = None
    follow: bool | None = None
    nosnippet: bool = False
    noimageindex: bool = False
    notranslate: bool = False
    indexifembedded: bool = False
    max_snippet: int | None = None
    max_image_preview: str | None = None
    max_video_preview: int | None = None
    unavailable_after: datetime | None = None
    extras: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _check_attributes(self)
        if self.unavailable_after is not None:
            object.__setattr__(self, "unavailable_after", _aware(self.unavailable_after))
        object.__setattr__(self, "extras", _clean_extras(self.extras))
        for token in self.extras:
            _check_extra(token)

    # ------------------------------------------------------------ constructors
    @classmethod
    def parse(cls, text: str | None) -> RobotsDirectives:
        """Parse a robots string. Never raises; ``None`` and ``""`` give an empty value."""
        if not text:
            return _EMPTY
        return _parse_cached(str(text))

    @classmethod
    def from_value(cls, value: Any) -> RobotsDirectives:
        """A ``RobotsDirectives`` from a string, a dict, ``None`` or a ``RobotsDirectives``.

        A dict maps attribute names (``index``, ``max_snippet``, ``extras``...) or
        directive names (``noindex``, ``max-snippet``...) to values. ``True`` writes
        the bare directive, ``False``/``None`` nothing; ``index``/``follow`` take
        ``True``/``False``. Every entry goes through the same parser as a string,
        so a bad value ends up in ``extras`` instead of raising. Any other type
        raises ``TypeError``.
        """
        if isinstance(value, RobotsDirectives):
            return value
        if isinstance(value, Promise):
            value = str(value)  # a lazy translation
        if value is None or isinstance(value, str):
            return cls.parse(value)
        if isinstance(value, dict):
            return cls.parse(", ".join(_dict_tokens(value)))
        raise TypeError(f"Cannot read robots directives from {type(value).__name__}.")

    # ---------------------------------------------------------------- combining
    def __or__(self, other: Any) -> RobotsDirectives:
        """Both values combined with the restrictive rule (``noindex`` beats ``index``...)."""
        if not isinstance(other, RobotsDirectives):
            if isinstance(other, (str, dict)) or other is None:
                other = RobotsDirectives.from_value(other)
            else:
                return NotImplemented
        return _combine(self, other)

    def __ror__(self, other: Any) -> RobotsDirectives:
        """``other | self`` with ``other`` a string, dict or ``None``: ``other``'s extras come first."""
        if isinstance(other, (str, dict)) or other is None:
            return _combine(RobotsDirectives.from_value(other), self)
        return NotImplemented

    # ------------------------------------------------------------------ output
    def serialise(self, *, compact: bool = False, header_safe: bool = False) -> str:
        """The normalised string: ``", "`` between directives, ``","`` when ``compact``.

        ``header_safe=True`` leaves out every extra that ``validate()`` would refuse
        (non-ASCII, malformed, too long), so the result can go into an HTTP header.
        """
        tokens = self.tokens()
        if header_safe:
            unsafe = set(self.extras) - {token for token in self.extras if not _token_errors((token,))}
            tokens = [token for token in tokens if token not in unsafe]
        return ("," if compact else ", ").join(tokens)

    def __str__(self) -> str:
        return self.serialise()

    def __bool__(self) -> bool:
        """``False`` when no directive is stated."""
        return self != _EMPTY

    def tokens(self) -> list[str]:
        """The directives in output order, one string each."""
        out: list[str] = []
        if self.index is not None:
            out.append("index" if self.index else "noindex")
        if self.follow is not None:
            out.append("follow" if self.follow else "nofollow")
        if self.nosnippet:
            out.append("nosnippet")
        if self.max_snippet is not None:
            out.append(f"max-snippet:{self.max_snippet}")
        if self.max_image_preview is not None:
            out.append(f"max-image-preview:{self.max_image_preview}")
        if self.max_video_preview is not None:
            out.append(f"max-video-preview:{self.max_video_preview}")
        out.extend(name for name in ("noimageindex", "notranslate", "indexifembedded") if getattr(self, name))
        if self.unavailable_after is not None:
            out.append(f"unavailable_after: {self.unavailable_after.isoformat()}")
        out.extend(self.extras)
        return out

    # ----------------------------------------------------------------- queries
    @property
    def is_noindex(self) -> bool:
        """``True`` when the value says ``noindex`` (or ``none``)."""
        return self.index is False

    @property
    def ineffective(self) -> tuple[str, ...]:
        """Extras that are accepted but have no effect in Google (``noarchive``...)."""
        return tuple(token for token in self.extras if token in _INEFFECTIVE)

    @property
    def unknown(self) -> tuple[str, ...]:
        """Extras that no major search engine documents (malformed known tokens excluded)."""
        return tuple(token for token in self.extras if _name(token) not in _KNOWN_NAMES)

    def validate(self) -> None:
        """Raise ``ValidationError`` with one message per malformed or unsafe token.

        Unknown but well-formed tokens pass; use :attr:`unknown` to refuse them.
        """
        errors = [ValidationError(message) for message in _token_errors(self.extras)]
        if errors:
            raise ValidationError(errors)


def _crawler_scoped(text: str) -> bool:
    """``True`` when ``text`` has a user-agent prefix (``googlebot: noindex``) in any token.

    Internal; used by the header code. Such values are not modelled (no per-crawler
    directives): parsing one reads the prefix as an unknown directive.
    """
    for token in _split(text):
        name, sep, _rest = token.partition(":")
        if sep and name.strip().lower() not in _KNOWN_NAMES:
            return True
    return False


# ------------------------------------------------------------------- helpers
def _check_attributes(directives: RobotsDirectives) -> None:
    """Raise ``TypeError``/``ValueError`` for a typed attribute of the wrong type or range."""
    for name in ("index", "follow"):
        value = getattr(directives, name)
        if value is not None and not isinstance(value, bool):
            raise TypeError(f"RobotsDirectives.{name} must be True, False or None.")
    for name in _FLAGS:
        if not isinstance(getattr(directives, name), bool):
            raise TypeError(f"RobotsDirectives.{name} must be a bool.")
    for name in ("max_snippet", "max_video_preview"):
        value = getattr(directives, name)
        if value is not None and (not _is_int(value) or value < -1):
            raise ValueError(f"RobotsDirectives.{name} must be an integer >= -1 or None.")
    if directives.max_image_preview not in (None, *_IMAGE_PREVIEW_VALUES):
        raise ValueError(f"RobotsDirectives.max_image_preview must be one of {_IMAGE_PREVIEW_VALUES} or None.")
    if directives.unavailable_after is not None and not isinstance(directives.unavailable_after, datetime):
        raise TypeError("RobotsDirectives.unavailable_after must be a datetime or None.")


def _check_extra(token: str) -> None:
    """Raise ``ValueError`` for an extra that would change meaning when parsed back."""
    if "," in token or _CONTROL.search(token):
        raise ValueError(f"Robots extra {token!r} contains a comma or a control character.")
    name, sep, value = token.partition(":")
    if _apply_token({}, name, value if sep else None):
        raise ValueError(f"Robots directive {token!r} has its own attribute; it cannot be an extra.")


def _name(token: str) -> str:
    return token.partition(":")[0]


def _aware(value: datetime) -> datetime:
    """``value`` in UTC; a naive value is taken as UTC. One instant has one spelling."""
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _clean_extras(extras: Any) -> tuple[str, ...]:
    """Extras as a tuple: name lower-cased, value stripped, no duplicates, no empties."""
    if isinstance(extras, str):
        extras = (extras,)
    seen: dict[str, None] = {}
    for raw in extras or ():
        token = _normal_token(str(raw))
        if token:
            seen.setdefault(token, None)
    return tuple(seen)


def _normal_token(raw: str) -> str:
    name, sep, value = raw.strip().partition(":")
    name = name.strip().lower()
    if not name:
        return ""
    return f"{name}:{value.strip()}" if sep else name


def _dict_tokens(data: dict) -> list[str]:
    tokens: list[str] = []
    for key, value in data.items():
        tokens.extend(_dict_entry_tokens(str(key), value))
    return tokens


def _dict_entry_tokens(key: str, value: Any) -> list[str]:
    """The tokens one dict entry stands for (``{"index": False}`` -> ``["noindex"]``)."""
    if key == "extras":
        return [value] if isinstance(value, str) else [str(item) for item in value or ()]
    name = key if key == "unavailable_after" else key.replace("_", "-")
    if name in ("index", "follow") and isinstance(value, bool):
        return [name if value else f"no{name}"]
    if value is True:
        return [name]
    if value is False and name in ("noindex", "nofollow"):
        return [name[2:]]  # {"noindex": False} means "index"
    if value is False or value is None:
        return []
    return [f"{name}:{_dict_value(name, value)}"]


def _dict_value(name: str, value: Any) -> str:
    """One dict value as token text. A comma cannot split it into more directives."""
    if isinstance(value, datetime):
        return _aware(value).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value)
    if name == "unavailable_after":
        when = _parse_date(text.strip())
        if when is not None:
            return when.isoformat()
    return text.replace(",", " ")


@lru_cache(maxsize=512)
def _parse_cached(text: str) -> RobotsDirectives:
    state: dict[str, Any] = {}
    extras: list[str] = []
    for token in _split(text):
        token = token.replace("\t", " ")
        if _CONTROL.search(token):
            logger.debug("Dropping robots token with control characters: %r", token)
            continue
        name, sep, value = token.partition(":")
        name, value = name.strip().lower(), value.strip()
        if not _apply_token(state, name, value if sep else None):
            if name in _MODELLED:
                logger.debug("Malformed robots directive kept as an extra: %r", token)
            extras.append(f"{name}:{value}" if sep else name)
    return _combine(_EMPTY, RobotsDirectives(extras=tuple(extras)), state)


@lru_cache(maxsize=512)
def _normalised_text(text: str) -> str:
    """``parse(text).serialise()``, cached: the hot path of every finalize."""
    return _parse_cached(text).serialise()


def _split(text: str) -> list[str]:
    """Non-empty comma-separated tokens, stripped.

    RFC 822 and RFC 850 dates start with a weekday and a comma
    (``unavailable_after: Friday, 25-Jun-10 15:00:00 GMT``): a token
    ``unavailable_after:<weekday>`` is joined with the next one when only the
    two together parse as a date.
    """
    parts = [part.strip() for part in text.split(",")]
    tokens: list[str] = []
    i = 0
    while i < len(parts):
        token = parts[i]
        if i + 1 < len(parts) and _weekday_date_start(token):
            joined = f"{token}, {parts[i + 1]}"
            if _parse_date(joined.partition(":")[2].strip()) is not None:
                token, i = joined, i + 1
        if token:
            tokens.append(token)
        i += 1
    return tokens


def _weekday_date_start(token: str) -> bool:
    name, sep, value = token.partition(":")
    return bool(sep) and name.strip().lower() == "unavailable_after" and value.strip().isalpha()


def _apply_token(state: dict[str, Any], name: str, value: str | None) -> bool:
    """Fold one token into ``state`` (restrictive rule). ``False`` when not modelled or malformed."""
    if value is None:
        return _apply_bare(state, name)
    parsed = _parse_value(name, value)
    if parsed is None:
        return False
    attr = name.replace("-", "_")
    state[attr] = _restrict(attr, state.get(attr), parsed)
    return True


_BARE = {
    "index": {"index": True},
    "noindex": {"index": False},
    "follow": {"follow": True},
    "nofollow": {"follow": False},
    "all": {"index": True, "follow": True},
    "none": {"index": False, "follow": False},
    **{flag: {flag: True} for flag in _FLAGS},
}


def _apply_bare(state: dict[str, Any], name: str) -> bool:
    values = _BARE.get(name)
    if values is None:
        return False
    for attr, value in values.items():
        state[attr] = _restrict(attr, state.get(attr), value)
    return True


def _parse_value(name: str, value: str) -> Any:
    """The typed value of a valued directive, or ``None`` when unknown or malformed."""
    if name in ("max-snippet", "max-video-preview"):
        try:
            number = int(value)
        except ValueError:
            return None
        return number if number >= -1 else None
    if name == "max-image-preview":
        lowered = value.lower()
        return lowered if lowered in _IMAGE_PREVIEW_VALUES else None
    if name == "unavailable_after":
        return _parse_date(value)
    return None


def _parse_date(value: str) -> datetime | None:
    """ISO 8601 (``django.utils.dateparse``), then RFC 822 / RFC 850 (``email.utils``)."""
    if not value:
        return None
    try:
        parsed = parse_datetime(value)
        if parsed is None:
            day = parse_date(value)  # Python 3.10: fromisoformat() does not read a date alone
            parsed = datetime(day.year, day.month, day.day) if day else None
    except (ValueError, OverflowError):
        parsed = None
    if parsed is None:
        try:
            parsed = parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError, OverflowError):
            return None
    return _aware(parsed) if isinstance(parsed, datetime) else None


def _restrict(attr: str, current: Any, new: Any) -> Any:
    """The more restrictive of two values of one attribute (``None`` = not stated)."""
    if current is None:
        return new
    if new is None:
        return current
    return _RESTRICTORS[attr](current, new)


def _limit_key(value: int) -> float:
    """Sort key for a length limit: ``-1`` (no limit) is the largest."""
    return float("inf") if value == -1 else value


def _earlier(a: Any, b: Any) -> Any:
    return min(a, b)


def _lowest_preview(a: str, b: str) -> str:
    return min(a, b, key=_IMAGE_PREVIEW_VALUES.index)


def _shorter_limit(a: int, b: int) -> int:
    return min(a, b, key=_limit_key)


# attribute -> combine two stated values into the more restrictive one
_RESTRICTORS = {
    "index": lambda a, b: a and b,  # False (noindex) wins
    "follow": lambda a, b: a and b,
    **{flag: (lambda a, b: a or b) for flag in _FLAGS},
    "max_snippet": _shorter_limit,
    "max_video_preview": _shorter_limit,
    "max_image_preview": _lowest_preview,
    "unavailable_after": _earlier,
}


def _combine(left: RobotsDirectives, right: RobotsDirectives, state: dict[str, Any] | None = None) -> RobotsDirectives:
    """``left`` and ``right`` (and an optional parsed ``state``) folded with :func:`_restrict`."""
    values: dict[str, Any] = {}
    for f in fields(RobotsDirectives):
        if f.name == "extras":
            continue
        value = _restrict(f.name, _stated(left, f.name), _stated(right, f.name))
        if state is not None:
            value = _restrict(f.name, value, state.get(f.name))
        if value is not None:
            values[f.name] = value
    return replace(_EMPTY, extras=left.extras + right.extras, **values)


def _stated(directives: RobotsDirectives, attr: str) -> Any:
    """An attribute's value, with an unset flag (``False``) read as not stated."""
    value = getattr(directives, attr)
    return None if attr in _FLAGS and value is False else value


def _token_errors(extras: tuple[str, ...]) -> list[str]:
    messages: list[str] = []
    for token in extras:
        if _name(token) in _MODELLED:
            messages.append(gettext("“%(token)s” is not a valid value for this directive.") % {"token": token})
        elif not _SAFE_EXTRA.match(token):
            messages.append(
                gettext(
                    "“%(token)s” is not a valid robots directive: use lower-case ASCII letters, digits, "
                    "“-” and “_”, optionally followed by “:” and a value of up to 64 characters."
                )
                % {"token": token}
            )
    return messages


_EMPTY = RobotsDirectives()


def is_noindex(robots: Any) -> bool:
    """Whether a robots value (string, dict, ``RobotsDirectives``, ``None``) says ``noindex``.

    Never raises: any other value, ``UNSET`` included, is ``False``.
    """
    try:
        return RobotsDirectives.from_value(robots).is_noindex
    except TypeError:
        return False
