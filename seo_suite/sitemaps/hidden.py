"""Hidden sitemaps: sections served only at a path the site owner chooses.

::

    SEO_SUITE = {
        "SITEMAPS": {"pages": "...PageSitemap", "products": "...ProductSitemap"},
        "SITEMAP_HIDDEN": {
            "secret_path": "k7f3q9x2m4p8r1t6w3z5",  # secret folder; or "secret_path_env": "SEO_SITEMAP_SECRET"
            "sections": ["products"],         # None / omitted: every section
            "index": "sitemap.xml",           # the hidden index, inside the folder
            "files": {"products": "products.xml"},
            "public_index": True,             # False: /sitemap.xml answers 404
            "verify_crawlers": False,         # True or ["google", "bing"]
            "client_ip_header": None,         # None: REMOTE_ADDR
            "trusted_proxies": 1,
        },
    }

A hidden section is left out of the public index and the public section URL
(404), and is served only at ``<path>/<file>``; the hidden index at
``<path>/<index>`` lists the hidden sections. This is obscurity, not access
control. ``seo_suite.sitemaps.urls`` mounts the paths through one URL pattern
with a converter (:class:`HiddenSitemapConverter`), so the secret never appears
in a URL pattern (Django's DEBUG 404 page lists patterns).

Fail closed: a malformed setting hides every section from the public views
and mounts nothing; an invalid path or a missing environment variable mounts
nothing. Problems are logged once and reported by check ``seo_suite.E046``;
neither ever prints the secret.

Public: :func:`hidden_sitemaps`, :class:`HiddenSitemaps`, :class:`HiddenTarget`,
:func:`generate_secret_path`. The converter and the parsing helpers are internal.
"""

from __future__ import annotations

import hmac
import logging
import os
import re
import secrets
import string
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from ..conf import get_settings

logger = logging.getLogger("seo_suite")

#: Keys ``SITEMAP_HIDDEN`` accepts.
KEYS = frozenset(
    {
        "secret_path",
        "secret_path_env",
        "sections",
        "index",
        "files",
        "public_index",
        "verify_crawlers",
        "client_ip_header",
        "trusted_proxies",
    }
)
#: Search engines whose crawlers ``verify_crawlers`` can check (``seo_suite.sitemaps.crawlers``).
ENGINES = ("google", "bing")
DEFAULT_INDEX = "sitemap.xml"
DEFAULT_SECRET_LENGTH = 24
SECRET_LENGTH_RANGE = (16, 128)
_SECRET_ALPHABET = string.ascii_lowercase + string.digits

#: One path segment: RFC 3986 unreserved characters, not starting with a dot (no ``.``/``..``).
_SEGMENT_RE = re.compile(r"[A-Za-z0-9_~-][A-Za-z0-9._~-]*\Z")
_SECTION_NAME_RE = re.compile(r"[a-z0-9_-]+\Z")
_META_KEY_RE = re.compile(r"[A-Z][A-Z0-9_]*\Z")
#: Paths the public include serves at the root; a hidden path must differ from them.
_PUBLIC_PATH_RE = re.compile(r"(sitemap\.xml|sitemap-[-a-zA-Z0-9_]+\.xml)\Z")


@dataclass(frozen=True)
class HiddenTarget:
    """One mounted hidden path; ``section`` is ``None`` for the hidden index."""

    path: str
    section: str | None = None

    def __str__(self) -> str:  # used by reverse() through the converter's to_url
        return self.path


@dataclass(frozen=True)
class HiddenSitemaps:
    """The parsed ``SITEMAP_HIDDEN`` setting.

    ``configured``: the setting is not empty. ``sections``: the hidden section
    names, ``None`` for every section. ``mounted``: the paths are valid and
    served. ``section_paths`` maps each hidden section to its mounted path
    (empty when not mounted). ``problems`` are messages without the secret.
    """

    configured: bool = False
    sections: frozenset[str] | None = frozenset()
    mounted: bool = False
    prefix: str = ""
    index_path: str | None = None
    section_paths: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}), hash=False)
    public_index: bool = True
    verify_crawlers: tuple[str, ...] = ()
    client_ip_header: str | None = None
    trusted_proxies: int = 1
    problems: tuple[str, ...] = ()
    #: Name of the ``secret_path_env`` variable when it is missing or empty (nothing is mounted).
    missing_env: str | None = None

    def is_hidden(self, name: str) -> bool:
        """Whether section ``name`` is served only at its hidden path."""
        return self.configured and (self.sections is None or name in self.sections)

    def targets(self) -> tuple[HiddenTarget, ...]:
        """Every mounted path: the index first, then the sections in setting order."""
        if not self.mounted:
            return ()
        found = [HiddenTarget(self.index_path)] if self.index_path else []
        return tuple(found + [HiddenTarget(path, name) for name, path in self.section_paths.items()])


OFF = HiddenSitemaps()


def generate_secret_path(length: int = DEFAULT_SECRET_LENGTH) -> str:
    """A random folder name of lower-case letters and digits (24 characters: about 124 bits)."""
    low, high = SECRET_LENGTH_RANGE
    if isinstance(length, bool) or not isinstance(length, int) or not low <= length <= high:
        raise ValueError("length must be a whole number from 16 to 128")
    return "".join(secrets.choice(_SECRET_ALPHABET) for _ in range(length))


# --- parsing --------------------------------------------------------------------------


def _strip_slashes(value: str) -> str:
    """Drop one leading and one trailing ``/`` (``"/secret/"`` is a common way to write a folder)."""
    if value.startswith("/"):
        value = value[1:]
    if value.endswith("/"):
        value = value[:-1]
    return value


def path_problem(value: Any, what: str, *, file: bool) -> str | None:
    """Why ``value`` is not a usable hidden path (``None`` when it is). Never repeats the value."""
    if not isinstance(value, str):
        return f"{what} must be a string"
    value = _strip_slashes(value)
    if not value:
        return None if not file else f"{what} must not be empty"
    if not all(_SEGMENT_RE.match(segment) for segment in value.split("/")):
        return (
            f"{what} may hold only letters, digits, '-', '_', '.', '~' and '/' between segments; "
            "no empty, '.' or '..' segment, and no segment starting with '.'"
        )
    if file and not value.endswith(".xml"):
        return f"{what} must end with '.xml'"
    return None


class _Parser:
    """Builds :class:`HiddenSitemaps` from the raw setting; collects problems instead of raising."""

    def __init__(self, raw: dict, section_names: list[str], environ: Mapping[str, str]):
        self.raw = raw
        self.section_names = section_names
        self.environ = environ
        self.problems: list[str] = []
        self.missing_env: str | None = None

    def problem(self, message: str) -> None:
        self.problems.append(f"SEO_SUITE['SITEMAP_HIDDEN']: {message}")

    def parse(self) -> HiddenSitemaps:
        unknown = sorted(str(key) for key in self.raw if key not in KEYS)
        if unknown:
            self.problem(f"unknown key(s) {', '.join(unknown)}")
        sections = self.sections()
        hidden_names = [n for n in self.section_names if sections is None or n in sections]
        prefix = self.prefix()
        index = self.file_path("index", self.raw.get("index", DEFAULT_INDEX))
        paths = self.section_files(hidden_names)
        options = self.options()
        mounted_paths = self.mounted_paths(prefix, index, paths)
        mounted = not self.problems and not self.missing_env and prefix is not None and mounted_paths is not None
        index_path, section_paths = mounted_paths if mounted else (None, {})
        return HiddenSitemaps(
            configured=True,
            sections=sections,
            mounted=mounted,
            prefix=prefix or "",
            index_path=index_path,
            section_paths=MappingProxyType(dict(section_paths)),
            problems=tuple(self.problems),
            missing_env=self.missing_env,
            **options,
        )

    def sections(self) -> frozenset[str] | None:
        value = self.raw.get("sections")
        if value is None:
            return None
        if isinstance(value, str) or not isinstance(value, (list, tuple, set, frozenset)):
            self.problem("'sections' must be a list of section names; every section is hidden meanwhile")
            return None
        if not all(isinstance(name, str) for name in value):
            self.problem("'sections' must hold section names (strings); every section is hidden meanwhile")
            return None
        missing = sorted(set(value) - set(self.section_names))
        if missing:
            self.problem(f"'sections' names section(s) not in SITEMAPS: {', '.join(missing)}")
        return frozenset(value)

    def prefix(self) -> str | None:
        env = self.raw.get("secret_path_env")
        if env is not None:
            if not isinstance(env, str) or not env:
                self.problem("'secret_path_env' must be the name of an environment variable")
                return None
            if "secret_path" in self.raw:
                self.problem("set 'secret_path' or 'secret_path_env', not both")
                return None
            value = self.environ.get(env, "")
            if not value:
                # A warning, not a problem: build and CI steps run without the runtime secret.
                self.missing_env = env
                return None
        else:
            value = self.raw.get("secret_path", "")
        problem = path_problem(value, "'secret_path'", file=False)
        if problem:
            self.problem(problem)
            return None
        return _strip_slashes(value)

    def file_path(self, what: str, value: Any) -> str | None:
        problem = path_problem(value, f"'{what}'", file=True)
        if problem:
            self.problem(problem)
            return None
        return _strip_slashes(value)

    def section_files(self, hidden_names: list[str]) -> dict[str, str | None]:
        files = self.raw.get("files") or {}
        if not isinstance(files, dict):
            self.problem("'files' must be a dict of section name to file name")
            files = {}
        unknown = sorted(str(name) for name in files if name not in hidden_names)
        if unknown:
            self.problem(f"'files' names section(s) that are not hidden: {', '.join(unknown)}")
        return {
            name: self.file_path(f"files[{name!r}]", files.get(name, f"sitemap-{name}.xml")) for name in hidden_names
        }

    def options(self) -> dict[str, Any]:
        public_index = self.raw.get("public_index", True)
        if not isinstance(public_index, bool):
            self.problem("'public_index' must be True or False")
            public_index = True
        return {
            "public_index": public_index,
            "verify_crawlers": self.engines(),
            "client_ip_header": self.ip_header(),
            "trusted_proxies": self.proxies(),
        }

    def engines(self) -> tuple[str, ...]:
        value = self.raw.get("verify_crawlers", False)
        if value is False or value is None:
            return ()
        if value is True:
            return ENGINES
        if isinstance(value, (list, tuple)) and value and all(name in ENGINES for name in value):
            return tuple(dict.fromkeys(value))
        self.problem(f"'verify_crawlers' must be True, False or a list of {', '.join(map(repr, ENGINES))}")
        return ENGINES  # mounted is False anyway; keep the strictest value

    def ip_header(self) -> str | None:
        value = self.raw.get("client_ip_header")
        if value is None:
            return None
        if not isinstance(value, str) or not _META_KEY_RE.match(value):
            self.problem("'client_ip_header' must be a request.META key such as 'HTTP_X_FORWARDED_FOR'")
            return None
        return value

    def proxies(self) -> int:
        value = self.raw.get("trusted_proxies", 1)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            self.problem("'trusted_proxies' must be a whole number of 1 or more")
            return 1
        return value

    def mounted_paths(self, prefix, index, paths) -> tuple[str, dict[str, str]] | None:
        if prefix is None or index is None or any(path is None for path in paths.values()):
            return None

        def join(name: str) -> str:
            return f"{prefix}/{name}" if prefix else name

        index_path = join(index)
        section_paths = {name: join(path) for name, path in paths.items()}
        every = [index_path, *section_paths.values()]
        if len(set(every)) != len(every):
            self.problem("two hidden sitemaps have the same path")
            return None
        if any(_PUBLIC_PATH_RE.match(path) for path in every):
            self.problem(
                "a hidden path equals a public sitemap path (sitemap.xml or sitemap-<name>.xml); set 'secret_path'"
            )
            return None
        return index_path, section_paths


def parse(raw: Any, section_names: list[str], environ: Mapping[str, str] | None = None) -> HiddenSitemaps:
    """Parse a raw ``SITEMAP_HIDDEN`` value (internal; :func:`hidden_sitemaps` reads the settings)."""
    if raw is None or raw == {}:
        return OFF
    if not isinstance(raw, dict):
        return HiddenSitemaps(
            configured=True,
            sections=None,
            problems=("SEO_SUITE['SITEMAP_HIDDEN'] must be a dict; every section is hidden and nothing is mounted",),
        )
    return _Parser(raw, section_names, os.environ if environ is None else environ).parse()


def _section_names(raw_sitemaps: Any) -> list[str]:
    if not isinstance(raw_sitemaps, dict):
        return []
    return [name for name in raw_sitemaps if isinstance(name, str) and _SECTION_NAME_RE.match(name)]


_memo_lock = threading.Lock()
#: ``(raw SITEMAP_HIDDEN, raw SITEMAPS, env value, result)`` of the last parse; the raw values are
#: the merged settings' own objects, compared by identity (a settings reload makes new ones).
_memo: tuple[Any, Any, Any, HiddenSitemaps] | None = None
_logged: set[str] = set()


def hidden_sitemaps() -> HiddenSitemaps:
    """The current hidden-sitemap configuration (parsed once per settings load and env value)."""
    global _memo
    try:
        merged = get_settings()._merged
        raw, raw_sitemaps = merged.get("SITEMAP_HIDDEN"), merged.get("SITEMAPS")
        env_name = raw.get("secret_path_env") if isinstance(raw, dict) else None
        env_value = os.environ.get(env_name) if isinstance(env_name, str) and env_name else None
        memo = _memo
        if memo is not None and memo[0] is raw and memo[1] is raw_sitemaps and memo[2] == env_value:
            return memo[3]
        result = parse(raw, _section_names(raw_sitemaps))
    except Exception:  # noqa: BLE001 - fail closed: everything hidden, nothing mounted
        if "<unreadable>" not in _logged:
            _logged.add("<unreadable>")
            logger.exception("seo_suite: could not read SEO_SUITE['SITEMAP_HIDDEN']; every section hidden")
        return HiddenSitemaps(configured=True, sections=None, problems=("SITEMAP_HIDDEN could not be read",))
    with _memo_lock:
        _memo = (raw, raw_sitemaps, env_value, result)
        for message in result.problems:
            if message not in _logged:
                _logged.add(message)
                logger.error("seo_suite: %s (hidden sitemaps are not served until it is fixed)", message)
        if result.missing_env and result.missing_env not in _logged:
            _logged.add(result.missing_env)
            logger.warning(
                "seo_suite: the environment variable %s for SITEMAP_HIDDEN is not set; no hidden sitemap is served",
                result.missing_env,
            )
    return result


def match_target(path: str) -> HiddenTarget | None:
    """The mounted target for ``path``, compared in constant time against every mounted path."""
    found = None
    encoded = path.encode("utf-8")
    for target in hidden_sitemaps().targets():
        if hmac.compare_digest(encoded, target.path.encode("utf-8")):
            found = target
    return found


class HiddenSitemapConverter:
    """URL converter: matches only the mounted hidden paths (anything else: no match)."""

    regex = r"[A-Za-z0-9._~/-]+\.xml"

    def to_python(self, value: str) -> HiddenTarget:
        target = match_target(value)
        if target is None:
            raise ValueError("not a hidden sitemap path")
        return target

    def to_url(self, value) -> str:
        return value.path if isinstance(value, HiddenTarget) else str(value)


CONVERTER_NAME = "seo_suite_hidden_sitemap"


def register_converter() -> None:
    """Register :class:`HiddenSitemapConverter` once (``seo_suite.sitemaps.urls`` calls it)."""
    from django.urls import converters

    if CONVERTER_NAME not in converters.get_converters():
        converters.register_converter(HiddenSitemapConverter, CONVERTER_NAME)


def mentions_hidden(text: str, config: HiddenSitemaps | None = None) -> bool:
    """Whether ``text`` names the hidden folder or a mounted hidden path (after a ``/``).

    Used by check ``E047`` (``ROBOTS_SITEMAP_URLS``) and the robots.txt admin form.
    """
    config = hidden_sitemaps() if config is None else config
    if not config.configured or not isinstance(text, str):
        return False
    needles = ([config.prefix] if config.prefix else []) + [target.path for target in config.targets()]
    return any(re.search("/" + re.escape(needle) + r"(?![A-Za-z0-9._~-])", text) for needle in needles)


#: Rounds of percent-decoding :func:`reveals_hidden` applies (``%252F`` is two).
DECODE_ROUNDS = 5


def decoded_forms(text: str, rounds: int = DECODE_ROUNDS) -> list[str]:
    """``text`` and every form of it percent-decoding produces (``%xx`` and ``+``), until it stops changing."""
    from urllib.parse import unquote, unquote_plus

    forms = [text]
    current = text
    for _ in range(rounds):
        decoded = unquote(current)
        plus = unquote_plus(current)
        forms.extend(value for value in (decoded, plus) if value not in forms)
        if decoded == current and plus == current:
            break
        current = plus
    return forms


_NAME_BEFORE = r"(?<![A-Za-z0-9._~-])"
_NAME_AFTER = r"(?![A-Za-z0-9._~-])"


def reveals_hidden(text: str, config: HiddenSitemaps | None = None, *, anywhere: bool = False) -> bool:
    """Whether ``text`` would disclose a hidden sitemap, in any decoded form, ignoring case.

    Stricter than :func:`mentions_hidden`, for text that leaves the site: every
    percent-decoded form (``%xx``, ``+``, repeated) of the path, query and fragment,
    with or without a ``/`` before the name. By default a name must stand alone
    (``/<secret>x/`` is another name: the robots.txt form and check ``E047``);
    ``anywhere=True`` (IndexNow) refuses the secret folder inside any text.
    """
    config = hidden_sitemaps() if config is None else config
    if not config.configured or not isinstance(text, str):
        return False
    patterns = []
    if config.prefix:
        prefix = re.escape(config.prefix)
        patterns.append(prefix if anywhere else _NAME_BEFORE + prefix + _NAME_AFTER)
    patterns += [_NAME_BEFORE + re.escape(target.path) + _NAME_AFTER for target in config.targets()]
    if not patterns:
        return False
    pattern = re.compile("|".join(patterns), re.IGNORECASE)
    return any(pattern.search(form) for form in decoded_forms(text))


# --- robots.txt: lines that name a hidden sitemap are never served ---------------------------------

#: A robots.txt line, with its own line ending (CR, LF or CRLF; RFC 9309), so joining them gives the text back.
_ROBOTS_LINE_RE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+\Z")
#: Where a record's key ends: the colon, or whitespace for parsers that accept ``Sitemap <url>``.
_KEY_END_RE = re.compile(r"[:\s]")


def robots_lines(text: str) -> list[str]:
    """The lines of a robots.txt, each with its own line ending; ``"".join()`` gives ``text`` back."""
    return _ROBOTS_LINE_RE.findall(text)


def sitemap_record_value(line: str) -> str | None:
    """The value of a ``Sitemap`` record as lenient parsers read it, or ``None`` for any other line.

    Leading whitespace (any kind, a BOM too) is ignored, and any key that starts
    with ``sitemap`` or ``site-map``, in any case, counts: Google's parser matches
    the key by prefix. The value ends at a ``#`` comment or whitespace.
    """
    stripped = line.lstrip().lstrip("\ufeff").lstrip()
    match = _KEY_END_RE.search(stripped)
    if match is None or not stripped[: match.start()].lower().startswith(("sitemap", "site-map")):
        return None
    rest = stripped[match.start() :].lstrip()
    rest = rest[1:] if rest.startswith(":") else rest
    return (rest.strip().split("#", 1)[0].split() or [""])[0]


def _names_hidden(line: str, config: HiddenSitemaps) -> bool:
    return reveals_hidden(line.rstrip("\r\n"), config)


def hidden_sitemap_lines(text: str, config: HiddenSitemaps | None = None) -> list[str]:
    """The lines of a robots.txt ``text`` that name a hidden sitemap, whatever their key (:func:`reveals_hidden`)."""
    config = hidden_sitemaps() if config is None else config
    if not config.configured or not isinstance(text, str):
        return []
    return [line for line in robots_lines(text) if _names_hidden(line, config)]


def strip_hidden_sitemap_lines(text: str, config: HiddenSitemaps | None = None) -> str:
    """``text`` (a robots.txt) without the lines that name a hidden sitemap.

    Any line counts, whatever its key: ``Sitemap:``, ``Allow``/``Disallow``,
    comments and unknown keys alike, because lenient parsers and people read
    them all. Every other byte is kept, so the text comes back unchanged (the
    same object) when nothing is hidden or no line names a hidden path. If the
    check itself fails, the hidden paths cannot be known: every ``Sitemap``
    record is dropped (fail closed) and the error logged, while other lines,
    which may still name a hidden path, are kept.
    """
    try:
        config = hidden_sitemaps() if config is None else config
        if not config.configured or not isinstance(text, str):
            return text
        lines = robots_lines(text)
        kept = [line for line in lines if not _names_hidden(line, config)]
    except Exception:  # noqa: BLE001 - robots.txt is still served, without any Sitemap record
        logger.exception("seo_suite: could not check robots.txt for hidden sitemaps; its Sitemap lines are left out")
        return "".join(line for line in robots_lines(text) if sitemap_record_value(line) is None)
    return text if len(kept) == len(lines) else "".join(kept)
