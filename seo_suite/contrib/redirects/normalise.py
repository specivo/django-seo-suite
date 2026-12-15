"""Pure helpers shared by every redirect feature: path normalisation, keys, target kinds.

Nothing here touches the database or Django settings, so the functions can be
used from migrations, commands and import code alike.
"""

from __future__ import annotations

import hashlib
import re
from urllib.parse import quote, unquote, urlsplit

#: Characters kept as they are by :func:`normalise_path`: RFC 3986 ``pchar`` plus ``/``.
#: Letters, digits and ``_.-~`` are never quoted by :func:`urllib.parse.quote`.
PATH_SAFE = "/:@!$&'()*+,;="

#: Longest source or target a rule may have, in characters.
MAX_LENGTH = 2000

#: Prefix of every match key. A future change of the key format (for example a
#: case-insensitive flag) uses a new prefix, so old and new keys never collide.
KEY_VERSION = "v1"

EXACT = "exact"
REGEX = "regex"

#: Kinds of target returned by :func:`target_kind`.
TARGET_NONE = "none"
TARGET_INTERNAL = "internal"
TARGET_EXTERNAL = "external"
TARGET_INVALID = "invalid"

_SLASHES = re.compile(r"/{2,}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def normalise_path(path: str) -> str:
    """The canonical form of a URL path, as rules store it and the lookup compares it.

    - Only a path: a value that contains ``?`` or ``#`` is refused (``ValueError``), not stripped.
    - One leading slash; repeated slashes are collapsed.
    - Canonical percent-encoding: decoded, then encoded again with a fixed safe set,
      so ``/caf%c3%a9``, ``/caf%C3%A9`` and ``/café`` are one path. Bytes that are
      not UTF-8 keep their escape (``%FF``), but no request can reach such a source:
      Django re-escapes them in ``path_info``, so validation refuses them.
    - The trailing slash is removed, except on ``/`` itself, so ``/a/`` and ``/a`` match one rule.
    - Case is kept: ``/About`` and ``/about`` are different paths.
    """
    if not isinstance(path, str):
        raise TypeError(f"path must be a str, not {type(path).__name__}")
    if "?" in path or "#" in path:
        raise ValueError("a redirect source is a path only: it may not contain '?' or '#'")
    decoded = unquote(path, errors="surrogateescape")
    decoded = _SLASHES.sub("/", "/" + decoded.lstrip("/"))
    if len(decoded) > 1:
        decoded = decoded.rstrip("/") or "/"
    return quote(decoded, safe=PATH_SAFE, errors="surrogateescape")


def normalise_request_path(path: str) -> str:
    """The form :func:`normalise_path` gives, for a path that is already decoded (``request.path_info``).

    Django has decoded the path once; decoding it again would let ``/a%252Fb``
    (a literal ``%2F``) match the rule for ``/a/b``. So this only collapses
    slashes, strips the trailing one and encodes: a ``%`` in the decoded path
    becomes ``%25``, as the browser sent it.
    """
    if not isinstance(path, str):
        raise TypeError(f"path must be a str, not {type(path).__name__}")
    path = _SLASHES.sub("/", "/" + path.lstrip("/"))
    if len(path) > 1:
        path = path.rstrip("/") or "/"
    return quote(path, safe=PATH_SAFE, errors="surrogateescape")


def make_key(*parts: str) -> str:
    """A 64-character SHA-256 hex digest of ``parts`` joined by NUL, prefixed by the key version."""
    raw = "\x00".join((KEY_VERSION, *parts))
    return hashlib.sha256(raw.encode("utf-8", errors="surrogatepass")).hexdigest()


def match_key(match_type: str, language: str, source: str) -> str:
    """The key a rule is stored and looked up under (the site is the separate ``site_scope`` column).

    ``language`` ``""`` (all languages) is hashed as ``*``. ``source`` must already
    be normalised for exact rules; a regex rule hashes its pattern as written.
    """
    return make_key(match_type, language or "*", source)


def site_scope(site_id: int | None) -> int:
    """The non-null scope column value: 0 for all sites, otherwise the site id."""
    return 0 if site_id is None else int(site_id)


def normalise_language(language: str | None) -> str:
    """Language codes are compared lower-case with ``-`` (``en_US`` is ``en-us``); ``None`` and ``""`` mean all."""
    return (language or "").strip().lower().replace("_", "-")


def language_candidates(language: str | None) -> list[str]:
    """The rule languages that apply to a request language, most specific first, without ``""``.

    ``en-us`` → ``["en-us", "en"]``: a rule for ``en`` also answers ``en-us``,
    ``en-gb`` and every other ``en-*`` request.
    """
    language = normalise_language(language)
    if not language:
        return []
    base = language.split("-", 1)[0]
    return [language] if base == language else [language, base]


def language_applies(rule_language: str, language: str | None) -> bool:
    """Whether a rule for ``rule_language`` (``""`` = all) answers a request in ``language``."""
    return not rule_language or rule_language in language_candidates(language)


def specificity(rule_site_id, rule_language: str, site_id, language: str | None) -> int:
    """How specific an applicable rule is for a request: the site outweighs the language.

    4 for the request's own site, then 2 for its exact language or 1 for the
    base language (``en`` for an ``en-us`` request); rules for all sites and
    all languages score 0. The most specific applicable rule wins.
    """
    score = 4 if rule_site_id is not None and rule_site_id == site_id else 0
    candidates = language_candidates(language)
    if rule_language and rule_language in candidates:
        score += 2 if candidates.index(rule_language) == 0 else 1
    return score


def has_control_characters(value: str) -> bool:
    return bool(_CONTROL.search(value))


def _external_ok(target: str) -> bool:
    try:
        parts = urlsplit(target)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.netloc) and "\\" not in target and " " not in target


def target_kind(target: str) -> str:
    """Classify a stored target: none, internal (``/path``), external (``http(s)://host``) or invalid.

    Internal targets start with exactly one ``/``: ``//host`` and ``/\\host`` are
    read by browsers as another host, so they are invalid. External targets need
    an ``http`` or ``https`` scheme and a host. Control characters make any target invalid.
    """
    if not target:
        return TARGET_NONE
    if has_control_characters(target) or target != target.strip():
        return TARGET_INVALID
    if target.startswith("/"):
        return TARGET_INVALID if target.startswith(("//", "/\\")) else TARGET_INTERNAL
    return TARGET_EXTERNAL if _external_ok(target) else TARGET_INVALID


def target_path(target: str) -> str | None:
    """The normalised path of an internal target (query and fragment dropped), else ``None``."""
    if target_kind(target) != TARGET_INTERNAL:
        return None
    path = urlsplit(target).path or "/"
    return normalise_path(path)


def target_key(target: str) -> str:
    """Key of the path an internal target points at, or ``""`` for any other target.

    Rules whose source is that path have the same key in :func:`match_key` terms
    only together with their language, so this key hashes the path alone.
    """
    path = target_path(target)
    return "" if path is None else make_key("target", path)
