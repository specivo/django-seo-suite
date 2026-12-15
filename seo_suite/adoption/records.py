"""Snapshot records and the normalisation applied before two records are compared.

A **record** is one line of a snapshot file (JSON Lines): what one URL answered.
Readers of crawl exports produce the same shape, leaving out what the export does
not have. A key that is missing means "unknown" and is not compared; a key that is
present with an empty value means "the page has none".

======================  =====================================================
Key                     Value
======================  =====================================================
``schema``              record schema version (:data:`RECORD_VERSION`)
``url``                 the URL asked for, absolute when the host is known
``status``              HTTP status (``None``: the request failed, see ``error``)
``location``            ``Location`` header of a 3xx response
``x_robots_tag``        every ``X-Robots-Tag`` header value
``link``                every ``Link`` header value
``content_type``        ``Content-Type`` header
``title``, ``titles``   first ``<title>``; how many there are
``description``         first ``<meta name="description">``
``keywords``            first ``<meta name="keywords">``
``robots``              every ``<meta name="robots">`` content
``bot_robots``          ``{crawler name: [content, ...]}`` for ``<meta name="googlebot">`` etc.
``canonical``           first ``<link rel="canonical">``; ``canonicals`` how many
``hreflang``            ``[[language, href], ...]``
``og``, ``twitter``     ``{property: [content, ...]}``
``jsonld``              ``[{"types": [...], "hash": "..."}, ...]``
``h1``                  text of the first ``<h1>``
``jsonld_items``        ``[{"type", "hash", "rich", "retired"}, ...]`` per typed item
``content``             ``{"words", "hash", "simhash"}`` of the main content
``internal_links``      number of ``<a href>`` to the page's own host
``in_sitemap``          listed in one of the site's sitemaps (``None``: not known)
``section``             sitemap section the URL came from
``pattern``             URL pattern (Django route) the URL resolves to
``object``              ``"app_label.model_name:pk"`` of the sitemap item
``error``, ``truncated``  why the fetch failed; the body was longer than the cap
======================  =====================================================

The first line of a snapshot file is a header (``{"kind": "seo_snapshot", ...}``)
holding the run's settings and the site's ``robots.txt``.

**Normalisation** (:func:`comparable`), documented for users in the adoption guide:

- text (title, description, h1, keywords, Open Graph, Twitter): HTML entities decoded,
  Unicode NFC, runs of whitespace collapsed, ends trimmed; case kept;
- robots values: parsed by :class:`seo_suite.robots.RobotsDirectives` (case, order,
  spacing, ``none``/``all`` and duplicates do not matter), the defaults ``index`` and
  ``follow`` dropped; header values scoped to a crawler (``googlebot: noindex``) are
  kept apart per crawler;
- URLs (the key, canonical, ``Location``, hreflang targets): resolved against the page
  URL, scheme and host lower-cased, default ports and fragments dropped, percent-encoding
  in one form (:func:`seo_suite.robots_match.normalise_path`), a trailing slash dropped
  (except the root). Records are matched on path and query only unless the host is asked
  for, so an in-process snapshot matches a crawl of the live host.
"""

from __future__ import annotations

import html
import re
import unicodedata
from functools import lru_cache
from urllib.parse import urljoin, urlsplit

from ..htmlpage import PageData, collapse, parse_page
from ..robots import RobotsDirectives
from ..robots_match import normalise_path

#: Longest URL kept as written (the canonical seo_pin stores is checked against the column too).
MAX_URL_CHARS = 2000

__all__ = [
    "RECORD_VERSION",
    "comparable",
    "heuristic_pattern",
    "normalise_text",
    "normalise_url",
    "record_from_html",
    "record_from_response",
    "robots_text",
    "split_robots_header",
    "url_key",
]

#: Version of the record schema, written as ``schema`` in every record and the header.
#: Readers accept records without it (version 1). New keys may be added without a new
#: version; a key that changes meaning gets one.
RECORD_VERSION = 1

TEXT_FIELDS = ("title", "description", "h1", "keywords")
#: Robots tokens that only restate the default.
_DEFAULT_TOKENS = frozenset({"index", "follow"})
_UNSAFE = re.compile(r"[\x00-\x20\x7f]")
_DIGITS = re.compile(r"^\d+$")
_IDENTIFIER = re.compile(r"^(?=.*\d)[0-9a-fA-F-]{8,}$")
_DEFAULT_PORTS = {"http": 80, "https": 443}


# -- text and robots ---------------------------------------------------------------------
def normalise_text(value) -> str:
    """Entities decoded, NFC, whitespace collapsed. ``None`` gives ``""``."""
    if value is None:
        return ""
    return collapse(unicodedata.normalize("NFC", html.unescape(str(value))))


@lru_cache(maxsize=4096)
def robots_text(value: str) -> str:
    """A robots value in one form, without the default ``index``/``follow``."""
    tokens = RobotsDirectives.parse(value).tokens()
    return ", ".join(token for token in tokens if token not in _DEFAULT_TOKENS)


def split_robots_header(value: str) -> tuple[str | None, str]:
    """``(crawler, directives)`` of one ``X-Robots-Tag`` value; ``crawler`` is ``None`` for all.

    ``googlebot: noindex, nofollow`` scopes every directive of the value to ``googlebot``
    (Google's documented form). A first token whose name is a known directive
    (``unavailable_after: ...``) is not a crawler name.
    """
    name, sep, rest = value.partition(":")
    name = name.strip().lower()
    if sep and name and "," not in name and " " not in name and RobotsDirectives.parse(name).unknown:
        return name, rest
    return None, value


def _combined(values) -> RobotsDirectives:
    result = RobotsDirectives()
    for value in values:
        result = result | RobotsDirectives.parse(value)
    return result


def _effective_robots(raw: dict) -> dict[str, str]:
    """Per crawler (``"*"`` for all), what meta robots and ``X-Robots-Tag`` say together."""
    generic = list(raw.get("robots") or [])
    scoped: dict[str, list[str]] = {}
    for name, values in (raw.get("bot_robots") or {}).items():
        scoped.setdefault(str(name).lower(), []).extend(values or [])
    for header in raw.get("x_robots_tag") or []:
        crawler, directives = split_robots_header(str(header))
        if crawler is None:
            generic.append(directives)
        elif crawler in scoped or (len(scoped) < MAX_NAMES and crawler.isprintable()):
            scoped.setdefault(crawler, []).append(directives)
    everyone = _combined(generic)
    effective = {"*": ", ".join(t for t in everyone.tokens() if t not in _DEFAULT_TOKENS)}
    for crawler, values in scoped.items():
        tokens = (everyone | _combined(values)).tokens()
        effective[crawler[:100]] = ", ".join(t for t in tokens if t not in _DEFAULT_TOKENS)
    return effective


# -- URLs --------------------------------------------------------------------------------------
def _escape_unsafe(text: str) -> str:
    if not text.isascii() or "%" in text:  # plain ASCII without escapes is already in RFC 9309 form
        text = normalise_path(text)
    return _UNSAFE.sub(lambda m: f"%{ord(m.group()):02X}", text)


def normalise_url(url, base: str | None = None, *, keep_slash: bool = False) -> str | None:
    """One form of ``url`` (see the module docstring); ``None`` for an empty value."""
    if url is None:
        return None
    url = str(url).strip()
    if not url:
        return None
    try:
        if base:
            url = urljoin(base, url)
        parts = urlsplit(url)
        host = (parts.hostname or "").rstrip(".")
        port = parts.port
    except ValueError:  # a malformed host or port: compare the text as it is
        return _escape_unsafe(url)
    scheme = parts.scheme.lower()
    path = _escape_unsafe(parts.path or "/")
    if not keep_slash and len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/") or "/"
    query = _escape_unsafe(parts.query)
    tail = f"{path}?{query}" if query else path
    if not host:
        return tail
    netloc = host if port in (None, _DEFAULT_PORTS.get(scheme)) else f"{host}:{port}"
    return f"{scheme}://{netloc}{tail}" if scheme else f"//{netloc}{tail}"


def url_key(url, *, match_host: bool = False, keep_slash: bool = False) -> str:
    """The key two records are matched on: path and query, with the host when asked for.

    ``keep_slash`` keeps a trailing slash: the exact key that pairs ``/a/`` with ``/a/``
    before ``/a`` when both sides have both.
    """
    normal = normalise_url(url, keep_slash=keep_slash) or "/"
    if normal.startswith("/") and not normal.startswith("//"):
        return normal
    parts = urlsplit(normal)
    tail = f"{parts.path or '/'}?{parts.query}" if parts.query else (parts.path or "/")
    return f"{parts.netloc}{tail}" if match_host else tail


def _without_slash(exact: str) -> str:
    """The matching key of an exact key: the trailing slash of the path dropped (not the root's)."""
    path, mark, query = exact.partition("?")
    start = path.find("/")  # after the host of a ``--match-host`` key
    if start >= 0 and len(path) > start + 1 and path.endswith("/"):
        path = path[: start + 1] + path[start + 1 :].rstrip("/")
    return f"{path}{mark}{query}"


def heuristic_pattern(url) -> str:
    """A URL pattern guessed from the path: numbers become ``{n}``, ids ``{id}``, the last segment ``*``.

    Used when the URL does not resolve in the project's URLconf (a crawl of another
    site, a removed view). ``/blog/2024/05/my-post/`` gives ``/blog/{n}/{n}/*/``.
    """
    path = url_key(url).split("?", 1)[0]
    segments = [segment for segment in path.split("/") if segment]
    out = []
    for index, segment in enumerate(segments):
        if _DIGITS.match(segment):
            out.append("{n}")
        elif _IDENTIFIER.match(segment):
            out.append("{id}")
        elif index == len(segments) - 1 and index > 0:
            out.append("*")
        else:
            out.append(segment[:60])
    return "/" + "/".join(out) + ("/" if out else "")


# -- records ---------------------------------------------------------------------------------
def record_from_response(url: str, status: int | None, headers: dict[str, list[str]], body: str | None) -> dict:
    """The record of one response. ``headers`` maps lower-cased names to their values."""
    record: dict = {"schema": RECORD_VERSION, "url": url, "status": status}
    if status is not None and 300 <= status < 400:
        record["location"] = (headers.get("location") or [None])[0]
    record["x_robots_tag"] = list(headers.get("x-robots-tag") or [])
    record["link"] = list(headers.get("link") or [])
    record["content_type"] = (headers.get("content-type") or [""])[0]
    if body is not None and "html" in record["content_type"].lower():
        record.update(page_fields(parse_page(body, url)))
    return record


def record_from_html(url: str, html: str) -> dict:
    """The record of an HTML document fetched from ``url`` with status 200 (no headers)."""
    return {"schema": RECORD_VERSION, "url": url, "status": 200, **page_fields(parse_page(html, url))}


def page_fields(head: PageData) -> dict:
    """The record keys that come from the HTML."""
    return {
        "title": head.title,
        "titles": len(head.titles),
        "description": head.description,
        "keywords": head.keywords[0] if head.keywords else None,
        "robots": head.robots,
        "bot_robots": head.bot_robots,
        "canonical": head.canonical,
        "canonicals": len(head.canonicals),
        "hreflang": [list(pair) for pair in head.hreflang],
        "og": head.og,
        "twitter": head.twitter,
        "jsonld": [{"types": list(block.types), "hash": block.hash} for block in head.jsonld],
        "jsonld_items": [
            {"type": item.type, "hash": item.hash, "rich": item.rich, "retired": item.retired}
            for block in head.jsonld
            for item in block.items
        ],
        "h1": head.h1,
        "content": (
            {"words": head.content.words, "hash": head.content.hash, "simhash": head.content.simhash}
            if head.content is not None
            else None
        ),
        "internal_links": head.internal_links,
    }


def _joined(values) -> str:
    return " | ".join(normalise_text(value) for value in values or [])


#: Distinct names kept per record (Open Graph and Twitter properties, crawler names) and their length.
MAX_NAMES = 50
MAX_NAME_CHARS = 100


def _names(mapping: dict) -> list:
    """The first :data:`MAX_NAMES` keys of an untrusted mapping whose names are short and printable."""
    names = [k for k in mapping if len(str(k)) <= MAX_NAME_CHARS and str(k).isprintable()]
    return sorted(names, key=str)[:MAX_NAMES]


def _tags(raw: dict, key: str) -> dict[str, str]:
    tags = raw[key]
    return {
        str(name): _joined(tags[name] if isinstance(tags[name], list) else [tags[name]])
        for name in _names(tags)
        if str(name).startswith(f"{key}:")
    }


def _items(raw: dict, key: str) -> list:
    """A list value of an untrusted record: a non-list becomes a one-item list (or nothing)."""
    value = raw.get(key)
    if value is None:
        return []
    return list(value) if isinstance(value, list | tuple) else [value]


def _dicts(raw: dict, key: str) -> list[dict]:
    return [item for item in _items(raw, key) if isinstance(item, dict)]


def _status_value(status):
    return int(status) if isinstance(status, int | str) and str(status).strip().isdigit() else None


def _hreflang(raw: dict, base) -> list[str]:
    pairs = (item for item in _items(raw, "hreflang") if isinstance(item, list | tuple) and len(item) == 2)
    return sorted(
        {f"{normalise_text(lang).lower()} {normalise_url(href, None if '://' in str(href) else base) or ''}"
         for lang, href in pairs}
    )  # fmt: skip


def _jsonld(raw: dict, out: dict) -> None:
    if "jsonld" in raw:
        blocks = _dicts(raw, "jsonld")
        out["jsonld_types"] = sorted({str(t) for block in blocks for t in _items(block, "types")})
        out["jsonld_hashes"] = sorted(str(block.get("hash", "")) for block in blocks)
    if "jsonld_items" in raw:
        items = _dicts(raw, "jsonld_items")
        out["rich_types"] = sorted({str(i.get("type")) for i in items if i.get("rich")})
        out["retired_types"] = sorted({str(i.get("type")) for i in items if i.get("retired")})
        out["jsonld_items"] = sorted(f"{i.get('type')} {i.get('hash')}" for i in items)


def _robots(raw: dict, out: dict) -> None:
    if "robots" in raw:
        out["robots"] = robots_text(", ".join(str(v) for v in _items(raw, "robots")))
    if {"robots", "x_robots_tag", "bot_robots"} & raw.keys():
        bots = raw.get("bot_robots")
        out["effective_robots"] = dict(
            _effective_robots_of(
                tuple(str(v) for v in _items(raw, "robots")),
                tuple(str(v) for v in _items(raw, "x_robots_tag")),
                tuple((str(k), tuple(str(v) for v in _items(bots, k))) for k in _names(bots))
                if isinstance(bots, dict)
                else (),
            )
        )


@lru_cache(maxsize=4096)
def _effective_robots_of(robots: tuple, x_robots_tag: tuple, bot_robots: tuple) -> tuple:
    """:func:`_effective_robots` of one combination (few distinct ones on a site, so cached)."""
    raw = {"robots": list(robots), "x_robots_tag": list(x_robots_tag), "bot_robots": dict(bot_robots)}
    return tuple(_effective_robots(raw).items())


#: Record keys copied as they are, when present.
_PLAIN = ("titles", "canonicals", "internal_links")
_PASSTHROUGH = ("in_sitemap", "section", "pattern", "object", "error")
#: Record key -> how it is normalised (``raw value, base URL`` -> value).
_NORMALISERS = {
    "status": lambda value, base: _status_value(value),
    "location": normalise_url,
    "canonical": normalise_url,
    "link": lambda value, base: " | ".join(sorted(collapse(str(v)) for v in (value or []) if isinstance(value, list))),
    "content_type": lambda value, base: str(value or "").split(";")[0].strip().lower(),
    **{name: (lambda value, base: normalise_text(value)) for name in TEXT_FIELDS},
}


def _resolved(value, base: str | None) -> str:
    """``value`` made absolute against the page URL, otherwise as written (what seo_pin stores)."""
    text = str(value).strip()[:MAX_URL_CHARS]
    try:
        return urljoin(base, text) if base else text
    except ValueError:
        return text


def comparable(raw: dict, *, match_host: bool = False) -> dict:
    """The normalised form of a record: only the keys the record knows, ready to compare."""
    url = str(raw.get("url") or "")
    base = url if "://" in url else None
    exact = url_key(url, match_host=match_host, keep_slash=True)
    out: dict = {
        "url": url,
        "key": _without_slash(exact),
        "exact": exact,
    }
    _scalars(raw, out, base)
    _robots(raw, out)
    if "hreflang" in raw:
        out["hreflang"] = _hreflang(raw, base)
    for name in ("og", "twitter"):
        if isinstance(raw.get(name), dict):
            out[name] = _tags(raw, name)
    _jsonld(raw, out)
    if isinstance(raw.get("content"), dict):
        out["content"] = {k: raw["content"].get(k) for k in ("words", "hash", "simhash")}
    return out


def _scalars(raw: dict, out: dict, base: str | None) -> None:
    """The single-valued keys: normalised, copied as numbers, or passed through."""
    for name, normalise in _NORMALISERS.items():
        if name in raw:
            out[name] = normalise(raw[name], base)
    if out.get("canonical"):
        out["canonical_raw"] = _resolved(raw["canonical"], base)
    for name in _PLAIN:
        if isinstance(raw.get(name), int):
            out[name] = raw[name]
    for name in _PASSTHROUGH:
        if raw.get(name) is not None and isinstance(raw[name], str | bool | int):
            out[name] = raw[name]
