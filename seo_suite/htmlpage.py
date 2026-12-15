"""Read the SEO signals of an HTML page with the standard library's ``html.parser``.

Pure functions, no Django and no I/O, so every tool of the package that looks at a
rendered page (``seo_snapshot`` and ``seo_compare`` now, ``seo_check`` and the change
history later) reads a page the same way::

    from seo_suite.htmlpage import parse_page

    page = parse_page(html, url="https://example.com/a/")
    page.title, page.h1, page.canonical, page.content.words, page.internal_links

What is read (from anywhere in the document: pages put tags in the wrong place, and
crawlers read them there too):

- every ``<title>`` outside inline SVG (``titles``; ``title`` is the first);
- ``<meta name="description">``, ``"keywords"``, ``"robots"`` and robots meta tags for one
  crawler (``<meta name="googlebot">``: a name in :data:`BOT_META_NAMES` or ending in
  ``bot``), keyed by the lower-cased name;
- ``<link rel="canonical">`` (every one, in order) and ``<link rel="alternate" hreflang>``;
- ``<meta property="og:*">`` and ``<meta name="twitter:*">`` (``property`` also accepted
  for ``twitter:``), several values of one property kept in order;
- ``<script type="application/ld+json">``: per block the ``@type`` values and a hash; per
  typed item (the top object, list items, ``@graph`` items) its type, a hash, and whether
  Google shows rich results for it (:data:`RICH_RESULT_TYPES`);
- the text of the first ``<h1>``;
- the **main content** (:class:`Content`): word count, a hash and a 64-bit SimHash of
  the visible text. The heuristic: when the page has ``<main>`` (or ``role="main"``),
  only its text counts; otherwise all of ``<body>`` except ``nav``, ``header``,
  ``footer``, ``aside``, ``form``, ``script``, ``style``, ``noscript``, ``template``,
  ``svg``, ``iframe`` and elements with ``role`` ``navigation``, ``banner``,
  ``contentinfo``, ``complementary`` or ``search``. Words are ``\\w+`` runs,
  lower-cased; the hash is SHA-256 of the words joined by spaces; the SimHash is taken
  over 3-word shingles, so a typo moves a few bits and a rewrite moves many
  (:func:`similarity`). An element left open by bad markup can hide the text after it;
  the counts are a signal, not an exact measure;
- the number of **internal links**: ``<a href>`` that are relative or name the page's
  own host (``mailto:``, ``tel:``, ``javascript:`` and fragment-only links do not count).

Values are returned as written in the document after entity decoding, with runs of
whitespace collapsed. Nothing is validated: comparing and judging is the caller's job.
A document that is not HTML gives empty results, never an error.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import urlsplit

__all__ = [
    "BOT_META_NAMES",
    "RETIRED_RICH_RESULT_TYPES",
    "RICH_RESULT_TYPES",
    "Content",
    "JsonLdBlock",
    "JsonLdItem",
    "PageData",
    "collapse",
    "parse_page",
    "similarity",
]

#: Robots meta names for one crawler that do not end in ``bot``.
BOT_META_NAMES = frozenset({"googlebot-news", "slurp", "yandex", "baiduspider", "teoma"})

#: schema.org types Google Search shows rich results for. Checked against Google's search
#: gallery and feature pages (developers.google.com/search/docs/appearance/structured-data/)
#: on 2026-12-15. ``Dataset`` is left out (Dataset Search only since 2025-11).
RICH_RESULT_TYPES = frozenset(
    {
        "Article", "NewsArticle", "BlogPosting", "BreadcrumbList", "Event", "Product", "ProductGroup",
        "Review", "AggregateRating", "Recipe", "VideoObject", "JobPosting", "LocalBusiness", "Restaurant",
        "Organization", "SoftwareApplication", "MobileApplication", "WebApplication", "ItemList", "Course",
        "DiscussionForumPosting", "SocialMediaPosting", "ProfilePage", "QAPage", "Movie",
        "EmployerAggregateRating", "ImageObject", "MerchantReturnPolicy", "VacationRental",
    }
)  # fmt: skip
#: Types whose rich results Google retired: FAQ (limited 2023-08, gone 2026-05), HowTo (2023-09),
#: the 2025-06 phase-out (Book actions, Course info, ClaimReview, Estimated salary, Learning video,
#: Special announcement, Vehicle listing) and practice problems (``Quiz``, 2026-01). Losing one is
#: not critical.
RETIRED_RICH_RESULT_TYPES = frozenset(
    {"FAQPage", "HowTo", "ClaimReview", "SpecialAnnouncement", "Book", "Occupation", "Vehicle", "Car",
     "LearningResource", "Quiz"}
)  # fmt: skip

#: Characters of JSON-LD text kept per block; longer blocks are hashed but not parsed.
MAX_JSONLD_CHARS = 1_000_000
#: Values kept per repeated element (titles, canonicals, alternates, one og property, JSON-LD items).
MAX_REPEATS = 50
#: Characters kept per value.
MAX_VALUE_CHARS = 10_000
#: Words of main content kept for the hash and the SimHash (the count goes on).
MAX_CONTENT_WORDS = 200_000

_SPACE = re.compile(r"\s+")
_WORD = re.compile(r"\w+")
_BOT_NAME = re.compile(r"^[a-z0-9._-]*bot$")
_BOILERPLATE_TAGS = frozenset(
    {"nav", "header", "footer", "aside", "form", "script", "style", "noscript", "template", "svg", "iframe"}
)
_BOILERPLATE_ROLES = frozenset({"navigation", "banner", "contentinfo", "complementary", "search"})
_VOID = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
)
_NOT_LINKS = ("mailto:", "tel:", "javascript:", "data:", "#")


def collapse(value: str) -> str:
    """Runs of whitespace become one space; leading and trailing whitespace go."""
    return _SPACE.sub(" ", value).strip()


@dataclass(frozen=True)
class JsonLdItem:
    """One typed JSON-LD item: a ``@type`` value, the SHA-256 of the item, and rich-result status."""

    type: str
    hash: str
    rich: bool = False
    retired: bool = False


@dataclass(frozen=True)
class JsonLdBlock:
    """One ``application/ld+json`` script: its ``@type`` values and a SHA-256 of its content.

    ``hash`` covers the parsed JSON written with sorted keys, so formatting changes do not
    change it; a block that is not valid JSON is hashed as text and has ``valid=False``.
    ``text`` is the script's text as served (empty when it is longer than
    ``MAX_JSONLD_CHARS``); ``error`` says why ``valid`` is false: ``"too_large"``
    or ``"invalid_json: <reason>"``.
    """

    types: tuple[str, ...]
    hash: str
    valid: bool = True
    items: tuple[JsonLdItem, ...] = ()
    text: str = field(default="", repr=False, compare=False)
    error: str | None = None


@dataclass(frozen=True)
class Content:
    """The main content: ``words`` counted, ``hash`` (SHA-256 hex), ``simhash`` (64 bits as 16 hex)."""

    words: int
    hash: str
    simhash: str


@dataclass
class PageData:
    """What :func:`parse_page` found. Lists keep document order."""

    titles: list[str] = field(default_factory=list)
    descriptions: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    robots: list[str] = field(default_factory=list)
    bot_robots: dict[str, list[str]] = field(default_factory=dict)
    canonicals: list[str] = field(default_factory=list)
    hreflang: list[tuple[str, str]] = field(default_factory=list)
    og: dict[str, list[str]] = field(default_factory=dict)
    twitter: dict[str, list[str]] = field(default_factory=dict)
    jsonld: list[JsonLdBlock] = field(default_factory=list)
    h1: str | None = None
    content: Content | None = None
    internal_links: int = 0

    @property
    def title(self) -> str | None:
        return self.titles[0] if self.titles else None

    @property
    def description(self) -> str | None:
        return self.descriptions[0] if self.descriptions else None

    @property
    def canonical(self) -> str | None:
        return self.canonicals[0] if self.canonicals else None


# -- helpers -----------------------------------------------------------------------------
def _append(values: list, value) -> None:
    if len(values) < MAX_REPEATS:
        values.append(value)


def _clip(value: str | None) -> str:
    return collapse(value or "")[:MAX_VALUE_CHARS]


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def _canonical_json(data) -> str:
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def jsonld_block(text: str) -> JsonLdBlock:
    """The types, hash and typed items of one JSON-LD script's text."""
    if len(text) > MAX_JSONLD_CHARS:
        return JsonLdBlock((), _sha256(text.strip()), valid=False, error="too_large")
    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as exc:
        reason = "nested too deeply" if isinstance(exc, RecursionError) else str(exc)
        return JsonLdBlock((), _sha256(text.strip()), valid=False, text=text, error=f"invalid_json: {reason}"[:200])
    items = tuple(_typed_items(data))[:MAX_REPEATS]
    types = tuple(sorted({item.type for item in items}))
    return JsonLdBlock(types, _sha256(_canonical_json(data)), items=items, text=text)


def _typed_items(data, depth: int = 0):
    """Each typed object of a JSON-LD document: the top object, list items and ``@graph`` items."""
    if depth > 3:
        return
    if isinstance(data, list):
        for item in data[:MAX_REPEATS]:
            yield from _typed_items(item, depth + 1)
        return
    if not isinstance(data, dict):
        return
    value = data.get("@type")
    names = [name[:200] for name in (value if isinstance(value, list) else [value]) if isinstance(name, str) and name]
    if names:
        digest = _sha256(_canonical_json(data))
        for name in names:
            short = name.rsplit("/", 1)[-1]  # "https://schema.org/Product" is "Product"
            yield JsonLdItem(name, digest, short in RICH_RESULT_TYPES, short in RETIRED_RICH_RESULT_TYPES)
    graph = data.get("@graph")
    if isinstance(graph, list):
        yield from _typed_items(graph, depth + 1)


def simhash(words: list[str]) -> str:
    """64-bit SimHash over 3-word shingles (single words for shorter texts), as 16 hex digits.

    Bit ``b`` is set when more than half of the shingle hashes have it set. The bits are
    counted per byte position with :class:`collections.Counter` (a few distinct byte values
    per position), not shingle by shingle, which keeps a 5,000-word page at about 2 ms.
    """
    size = 3 if len(words) >= 3 else 1
    count = len(words) - size + 1
    if count <= 0:
        return f"{0:016x}"
    digests = b"".join(
        hashlib.blake2b(" ".join(words[start : start + size]).encode(), digest_size=8).digest()
        for start in range(count)
    )
    ones = [0] * 64
    for lane in range(8):  # byte 0 of the big-endian digest holds bits 63..56
        shift = (7 - lane) * 8
        for value, seen in Counter(digests[lane::8]).items():
            for bit in range(8):
                if value >> bit & 1:
                    ones[shift + bit] += seen
    result = sum(1 << bit for bit in range(64) if 2 * ones[bit] > count)
    return f"{result:016x}"


def similarity(a: str | None, b: str | None) -> float | None:
    """Share of equal bits of two SimHashes (1.0 the same text, about 0.5 unrelated texts)."""
    if not a or not b:
        return None
    try:
        distance = bin(int(a, 16) ^ int(b, 16)).count("1")
    except (TypeError, ValueError):  # not two hexadecimal strings (an untrusted record)
        return None
    if distance > 64:
        return None
    return 1 - distance / 64


def _nest(state: list, tag: str) -> None:
    """Another ``tag`` opened inside the tracked element of the same name."""
    if state[0] == tag:
        state[1] += 1


def _close(state: list, tag: str) -> None:
    """``tag`` closed: leave the tracked element when its own end tag comes."""
    if state[0] == tag:
        state[1] -= 1
        if state[1] <= 0:
            state[:] = [None, 0]


# -- the parser ----------------------------------------------------------------------------
class _PageParser(HTMLParser):
    def __init__(self, host: str | None) -> None:
        super().__init__(convert_charrefs=True)
        self.data = PageData()
        self._host = host
        self._capture: str | None = None  # "title", "h1" or "jsonld"
        self._buffer: list[str] = []
        self._buffered = 0
        self._h1_depth = 0
        self._svg_depth = 0  # <title> inside inline SVG is not the page title
        # Open boilerplate / main element: its tag name and how many of that tag are open in it.
        self._skip: list = [None, 0]
        self._main: list = [None, 0]
        self._main_seen = False
        self._body_words: list[str] = []
        self._main_words: list[str] = []
        self._body_count = 0
        self._main_count = 0

    # -- tags ----------------------------------------------------------------------
    def handle_starttag(self, tag, attrs):
        attributes = {name.lower(): (value or "") for name, value in attrs}
        self._track_content(tag, attributes)
        if self._capture == "h1":
            if tag == "h1":
                self._h1_depth += 1
            return
        if self._capture is not None:
            return
        if tag == "svg":
            self._svg_depth += 1
            return
        handler = _START.get(tag)
        if handler is not None:
            handler(self, attributes)

    def handle_startendtag(self, tag, attrs):
        # <meta ... /> and <link ... />: the same as an open tag (they never get content).
        if tag in ("meta", "link", "a"):
            self.handle_starttag(tag, attrs)
            if tag == "a":
                self.handle_endtag(tag)

    def handle_endtag(self, tag):
        _close(self._skip, tag)
        _close(self._main, tag)
        if self._capture is None:
            if tag == "svg" and self._svg_depth:
                self._svg_depth -= 1
            return
        if self._capture == "h1" and tag == "h1" and self._h1_depth:
            self._h1_depth -= 1
            return
        if tag == {"title": "title", "h1": "h1", "jsonld": "script"}[self._capture]:
            self._finish()

    def handle_data(self, data):
        if self._capture is not None and self._buffered <= MAX_JSONLD_CHARS:
            self._buffer.append(data)
            self._buffered += len(data)
        if self._capture not in ("title", "jsonld") and self._skip[0] is None:
            self._count_words(data)

    def close(self):
        super().close()
        if self._capture is not None:  # an element left open at the end of the document
            self._finish()
        words, count = (self._main_words, self._main_count) if self._main_seen else (self._body_words, self._body_count)
        self.data.content = Content(count, _sha256(" ".join(words)), simhash(words))

    # -- main content ---------------------------------------------------------------
    def _track_content(self, tag: str, attributes: dict) -> None:
        if tag in _VOID:
            return
        _nest(self._skip, tag)
        _nest(self._main, tag)
        role = attributes.get("role", "").strip().lower()
        if self._skip[0] is None and (tag in _BOILERPLATE_TAGS or role in _BOILERPLATE_ROLES):
            self._skip[:] = [tag, 1]
        elif self._main[0] is None and (tag == "main" or role == "main"):
            self._main[:] = [tag, 1]
            self._main_seen = True

    def _count_words(self, data: str) -> None:
        words = _WORD.findall(data.lower())
        if not words:
            return
        self._body_count += len(words)
        if len(self._body_words) < MAX_CONTENT_WORDS:
            self._body_words.extend(words[: MAX_CONTENT_WORDS - len(self._body_words)])
        if self._main[0] is not None:
            self._main_count += len(words)
            if len(self._main_words) < MAX_CONTENT_WORDS:
                self._main_words.extend(words[: MAX_CONTENT_WORDS - len(self._main_words)])

    # -- elements ------------------------------------------------------------------
    def _start_capture(self, kind: str) -> None:
        self._capture = kind
        self._buffer = []
        self._buffered = 0

    def _finish(self) -> None:
        text = "".join(self._buffer)
        kind, self._capture, self._buffer = self._capture, None, []
        if kind == "title":
            _append(self.data.titles, _clip(text))
        elif kind == "h1":
            self.data.h1 = _clip(text)
        elif kind == "jsonld":
            _append(self.data.jsonld, jsonld_block(text))

    def _title(self, attributes) -> None:
        if not self._svg_depth:
            self._start_capture("title")

    def _h1(self, attributes) -> None:
        if self.data.h1 is None:
            self._h1_depth = 0
            self._start_capture("h1")

    def _script(self, attributes) -> None:
        if attributes.get("type", "").split(";")[0].strip().lower() == "application/ld+json":
            self._start_capture("jsonld")

    def _meta(self, attributes) -> None:
        content = _clip(attributes.get("content"))
        name = attributes.get("name", "").strip().lower()
        prop = attributes.get("property", "").strip().lower()
        if prop.startswith(("og:", "twitter:")):
            target = self.data.og if prop.startswith("og:") else self.data.twitter
            _append(target.setdefault(prop[:100], []), content)
        elif name.startswith("twitter:"):
            _append(self.data.twitter.setdefault(name[:100], []), content)
        elif name in ("description", "keywords", "robots"):
            _append(
                {"description": self.data.descriptions, "keywords": self.data.keywords}.get(name, self.data.robots),
                content,
            )
        elif (name in BOT_META_NAMES or _BOT_NAME.match(name)) and (
            name in self.data.bot_robots or len(self.data.bot_robots) < MAX_REPEATS
        ):
            _append(self.data.bot_robots.setdefault(name[:100], []), content)

    def _link(self, attributes) -> None:
        rel = attributes.get("rel", "").lower().split()
        href = _clip(attributes.get("href"))
        if "canonical" in rel:
            _append(self.data.canonicals, href)
        elif "alternate" in rel and "hreflang" in attributes:
            _append(self.data.hreflang, (_clip(attributes["hreflang"]).lower(), href))

    def _anchor(self, attributes) -> None:
        href = attributes.get("href", "").strip()
        if not href or href.lower().startswith(_NOT_LINKS):
            return
        try:
            parts = urlsplit(href)
            host = parts.hostname
        except ValueError:
            return
        if parts.scheme and parts.scheme.lower() not in ("http", "https"):
            return
        if host is None or (self._host is not None and host == self._host):
            self.data.internal_links += 1


_START = {
    "title": _PageParser._title,
    "h1": _PageParser._h1,
    "script": _PageParser._script,
    "meta": _PageParser._meta,
    "link": _PageParser._link,
    "a": _PageParser._anchor,
}


def parse_page(html: str, url: str | None = None) -> PageData:
    """The SEO signals of ``html`` (see the module docstring). Never raises for odd markup.

    ``url`` is the page's own URL; its host decides which absolute links are internal
    (without it only relative links count).
    """
    try:
        host = urlsplit(url).hostname if url else None
    except ValueError:
        host = None
    parser = _PageParser(host)
    try:
        parser.feed(html)
        parser.close()
    except (AssertionError, ValueError):  # very malformed markup in older Pythons' parser
        if parser.data.content is None:
            parser.data.content = Content(0, _sha256(""), simhash([]))
    return parser.data
