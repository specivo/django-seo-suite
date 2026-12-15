"""``hreflang.*``: ``<link rel="alternate" hreflang>`` sets of indexable pages."""

from __future__ import annotations

import re
from urllib.parse import urljoin

from ..registry import Finding, Rule

#: ISO 639-1 language codes (Google reads hreflang languages in this format).
LANGUAGES = frozenset(
    """aa ab ae af ak am an ar as av ay az ba be bg bh bi bm bn bo br bs ca ce ch co cr cs cu cv cy da de dv dz ee el
    en eo es et eu fa ff fi fj fo fr fy ga gd gl gn gu gv ha he hi ho hr ht hu hy hz ia id ie ig ii ik io is it iu ja
    jv ka kg ki kj kk kl km kn ko kr ks ku kv kw ky la lb lg li ln lo lt lu lv mg mh mi mk ml mn mr ms mt my na nb nd
    ne ng nl nn no nr nv ny oc oj om or os pa pi pl ps pt qu rm rn ro ru rw sa sc sd se sg si sk sl sm sn so sq sr ss
    st su sv sw ta te tg th ti tk tl tn to tr ts tt tw ty ug uk ur uz ve vi vo wa wo xh yi yo za zh zu""".split()
)
_CODE = re.compile(r"^(?P<lang>[a-z]{2})(-[a-z]{4})?(-(?P<region>[a-z]{2}|\d{3}))?$")
#: Region codes people write that ISO 3166-1 does not have, with the right one.
_WRONG_REGIONS = {"uk": "gb"}


def code_problem(code: str) -> str | None:
    """Why ``code`` is not a hreflang value Google reads, or ``None``."""
    value = code.strip().lower()
    if value == "x-default":
        return None
    match = _CODE.match(value)
    if match is None:
        return "not language(-script)(-region), such as en, en-GB or zh-Hant"
    if match["lang"] not in LANGUAGES:
        return f"{match['lang']} is not an ISO 639-1 language code"
    if match["region"] in _WRONG_REGIONS:
        return f"region {match['region'].upper()} is not ISO 3166-1 (use {_WRONG_REGIONS[match['region']].upper()})"
    return None


def _alternates(page):
    if page.head is None or not page.head.hreflang or not page.ok:
        return []
    return page.head.hreflang


class Invalid(Rule):
    id = "hreflang.invalid"
    severity = "warning"
    description = "A hreflang code is not a valid language(-region) or x-default, or its href is relative."
    hint = "Use ISO 639-1 languages, ISO 3166-1 regions and absolute URLs; search engines ignore bad entries."

    def check_page(self, page, run):
        for code, href in _alternates(page):
            problem = code_problem(code)
            if problem is None and not href.lower().startswith(("http://", "https://")):
                problem = f"href {href!r} is not absolute"
            if problem:
                yield Finding(
                    self.id, page.url, f"hreflang={code!r}: {problem}", detail={"hreflang": code, "href": href}
                )


class NoSelf(Rule):
    id = "hreflang.no_self"
    severity = "warning"
    description = "The page lists alternates but none points to itself."
    hint = "Include the page itself in its hreflang set."

    def check_page(self, page, run):
        alternates = _alternates(page)
        if alternates and page.canonical_is_self:
            own = run.key(page.url)
            if not any(run.is_internal(href) and run.key(urljoin(page.url, href)) == own for _code, href in alternates):
                yield Finding(self.id, page.url, f"{len(alternates)} alternates, none to this URL")


class NoReturn(Rule):
    id = "hreflang.no_return"
    severity = "warning"
    description = "Page A lists B as an alternate, B was checked, and B does not list A."
    hint = "Alternates must link to each other; search engines ignore a pair without the return link."

    def check_page(self, page, run):
        for code, href in _alternates(page):
            target = urljoin(page.url, href)
            if run.is_internal(target):
                run.store_edge(self.id, page.url, target, code)
        return ()

    def finish(self, run):
        for source, target, code in run.unreturned(self.id):
            yield Finding(
                self.id,
                source,
                f"{target} (hreflang={code}) does not link back",
                detail={"target": target, "hreflang": code},
            )


class NoXDefault(Rule):
    id = "hreflang.no_x_default"
    severity = "info"
    description = "The page lists alternates without x-default."
    hint = "Add an x-default alternate for visitors whose language has no version (HREFLANG_X_DEFAULT)."

    def check_page(self, page, run):
        alternates = _alternates(page)
        if alternates and not any(code.strip().lower() == "x-default" for code, _href in alternates):
            yield Finding(self.id, page.url, f"{len(alternates)} alternates, no x-default")


RULES = (Invalid(), NoSelf(), NoReturn(), NoXDefault())
