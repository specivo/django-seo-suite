"""The links of an HTML page, for ``seo_check --links``: pure functions, no Django and no I/O.

::

    from seo_suite.checking.linkparse import extract_links

    for link in extract_links(html, "https://example.com/blog/"):
        link.url, link.tag     # "https://example.com/about/", "a"

What is read, in document order:

- ``<a href>`` and ``<area href>`` (tag ``a``, ``area``);
- ``<img src>`` (``img``), every candidate of ``<img srcset>`` and ``<source srcset>``
  (``srcset``), descriptors (``2x``, ``640w``) dropped.

``rel=canonical`` and hreflang alternates are left to the ``canonical.*`` and ``hreflang.*``
rules. URLs are resolved against the first ``<base href>`` of the document (wherever it is, as
browsers do) or the page URL; tabs and newlines inside a URL are removed and the fragment
is dropped. Links that are not ``http(s)`` (``mailto:``, ``tel:``, ``javascript:``,
``data:``, ...), fragment-only links and URLs that cannot be parsed are skipped. The
contents of ``<script>`` and ``<style>`` are not markup, so links written there are not
read. Entities in attributes are decoded by the parser.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit, urlunsplit

__all__ = ["MAX_LINKS", "MAX_URL_CHARS", "Link", "extract_links", "normalise_target", "srcset_urls"]

#: Links kept per page (the rest are ignored; a page with more is unusual).
MAX_LINKS = 20_000
#: Longer URLs are skipped.
MAX_URL_CHARS = 2_000
_STRIP = re.compile(r"[\t\n\r]")
_DEFAULT_PORTS = {"http": 80, "https": 443}


@dataclass(frozen=True)
class Link:
    """One link of a page: the absolute target URL (no fragment) and the element it came from."""

    url: str
    tag: str


def srcset_urls(value: str) -> list[str]:
    """The URLs of a ``srcset`` value (the HTML standard's candidate parsing, simplified).

    A URL runs to the next whitespace; a URL ending in commas ends its candidate there;
    otherwise the descriptors run to the next comma outside parentheses.
    """
    urls: list[str] = []
    position, length = 0, len(value)
    while position < length:
        while position < length and (value[position].isspace() or value[position] == ","):
            position += 1
        end = position
        while end < length and not value[end].isspace():
            end += 1
        url = value[position:end]
        if url.endswith(","):
            url = url.rstrip(",")
            position = end
        else:
            position = _after_descriptors(value, end)
        if url:
            urls.append(url)
    return urls


def _after_descriptors(value: str, position: int) -> int:
    depth = 0
    while position < len(value):
        char = value[position]
        if char == "(":
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
        elif char == "," and depth == 0:
            break
        position += 1
    return position + 1


def normalise_target(href: str, base: str) -> str | None:
    """``href`` made absolute against ``base``: scheme and host lower-cased, default port and
    fragment dropped, empty path ``/``. ``None`` when it is not an http(s) URL."""
    href = _STRIP.sub("", href).strip()
    if not href or href.startswith("#") or len(href) > MAX_URL_CHARS:
        return None
    try:
        parts = urlsplit(urljoin(base, href))
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS or not parts.hostname:
        return None
    host = parts.hostname
    netloc = f"[{host}]" if ":" in host else host
    if parts.username is not None or parts.password is not None:
        netloc = f"***@{netloc}"  # never stored or printed; the checker refuses such links
    if port is not None and port != _DEFAULT_PORTS[scheme]:
        netloc = f"{netloc}:{port}"
    return urlunsplit((scheme, netloc, parts.path or "/", parts.query, ""))


class _LinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.base: str | None = None
        self.raw: list[tuple[str, str]] = []

    def handle_starttag(self, tag, attrs):
        handler = _HANDLERS.get(tag)
        if handler is not None and len(self.raw) < MAX_LINKS:
            handler(self, {name.lower(): (value or "") for name, value in attrs})

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def _add(self, href: str, tag: str) -> None:
        if href and len(self.raw) < MAX_LINKS:
            self.raw.append((href, tag))

    def _base(self, attributes) -> None:
        if self.base is None and attributes.get("href", "").strip():
            self.base = attributes["href"]

    def _anchor(self, attributes, tag="a") -> None:
        self._add(attributes.get("href", ""), tag)

    def _area(self, attributes) -> None:
        self._anchor(attributes, "area")

    def _img(self, attributes) -> None:
        self._add(attributes.get("src", ""), "img")
        self._srcset(attributes)

    def _srcset(self, attributes) -> None:
        for url in srcset_urls(attributes.get("srcset", "")):
            self._add(url, "srcset")


_HANDLERS = {
    "a": _LinkParser._anchor,
    "area": _LinkParser._area,
    "base": _LinkParser._base,
    "img": _LinkParser._img,
    "source": _LinkParser._srcset,
}


def extract_links(html: str, page_url: str) -> list[Link]:
    """The http(s) links of ``html`` (see the module docstring), in document order, duplicates kept.

    Never raises for odd markup: what was read before the parser gave up is returned.
    """
    parser = _LinkParser()
    try:
        parser.feed(html)
        parser.close()
    except (AssertionError, ValueError):  # very malformed markup in older Pythons' parser
        pass
    try:
        base = urljoin(page_url, _STRIP.sub("", parser.base).strip()) if parser.base else page_url
    except ValueError:
        base = page_url
    links = []
    for href, tag in parser.raw:
        url = normalise_target(href, base)
        if url is not None:
            links.append(Link(url, tag))
    return links
