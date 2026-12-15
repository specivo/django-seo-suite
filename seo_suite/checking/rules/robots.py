"""``robots.*``: meta robots, ``X-Robots-Tag`` and robots.txt against the sitemap."""

from __future__ import annotations

from ..registry import Finding, Rule

FETCHED = frozenset({"render", "http"})
#: Crawlers whose robots.txt group decides "blocked" (each falls back to ``*``).
CRAWLERS = ("Googlebot", "Bingbot")


def _blocked_for(run, page) -> list[str]:
    return [agent for agent in CRAWLERS if run.robots_allowed(page.path, agent) is False]


class NoindexInSitemap(Rule):
    id = "robots.noindex_in_sitemap"
    severity = "warning"
    description = "A sitemap URL is noindex (meta robots or X-Robots-Tag)."
    hint = "Remove noindex, or leave the URL out of the sitemap (SeoSitemap.exclude_noindex)."

    def check_page(self, page, run):
        if page.in_sitemap and page.ok and page.noindex:
            yield Finding(self.id, page.url, f"robots: {page.robots()}", detail={"robots": str(page.robots())})


class BlockedInSitemap(Rule):
    id = "robots.blocked_in_sitemap"
    severity = "error"
    description = "robots.txt disallows a sitemap URL for Googlebot or Bingbot."
    hint = "Allow the URL in robots.txt, or leave it out of the sitemap."

    def check_page(self, page, run):
        if page.in_sitemap:
            blocked = _blocked_for(run, page)
            if blocked:
                yield Finding(self.id, page.url, f"disallowed for {', '.join(blocked)}", detail={"crawlers": blocked})


class NoindexBlocked(Rule):
    id = "robots.noindex_blocked"
    severity = "warning"
    description = "A noindex page is also disallowed in robots.txt, so crawlers never see the noindex."
    hint = "Allow crawling so the noindex can be read; a blocked URL can still be indexed from links."

    def check_page(self, page, run):
        if page.ok and page.noindex:
            blocked = _blocked_for(run, page)
            if blocked:
                yield Finding(self.id, page.url, f"noindex, and disallowed for {', '.join(blocked)}")


def _index_tokens(values) -> set[str]:
    tokens = set()
    for value in values:
        for token in str(value).lower().replace(";", ",").split(","):
            token = token.strip()
            if token in ("index", "noindex", "all", "none"):
                tokens.add("noindex" if token == "none" else "index" if token == "all" else token)
    return tokens


class Conflict(Rule):
    id = "robots.conflict"
    severity = "warning"
    description = (
        "One robots value says both index and noindex (warning), or meta robots and X-Robots-Tag disagree (info)."
    )
    hint = "Say it once: one robots meta tag or one header, and one of index/noindex."
    modes = FETCHED

    def check_page(self, page, run):
        meta = list(page.head.robots) if page.head is not None else []
        headers = [value for value in page.header("x-robots-tag") if ":" not in value.split(",")[0]]
        for source, values in (("meta robots", meta), ("X-Robots-Tag", headers)):
            for value in values:
                if _index_tokens([value]) == {"index", "noindex"}:
                    yield Finding(self.id, page.url, f"{source} {value!r} says index and noindex", "warning")
                    return
        meta_tokens, header_tokens = _index_tokens(meta), _index_tokens(headers)
        if meta_tokens and header_tokens and meta_tokens != header_tokens:
            yield Finding(
                self.id, page.url, f"meta robots says {'/'.join(sorted(meta_tokens))}, X-Robots-Tag "
                f"{'/'.join(sorted(header_tokens))} (the more restrictive applies)", "info",
            )  # fmt: skip


class NofollowPage(Rule):
    id = "robots.nofollow_page"
    severity = "info"
    description = "An indexable page is nofollow as a whole."
    hint = "Remove nofollow unless no link on the page should be followed."

    def check_page(self, page, run):
        if page.ok and not page.noindex and page.robots().follow is False:
            yield Finding(self.id, page.url, f"robots: {page.robots()}")


class UnavailableAfterPast(Rule):
    id = "robots.unavailable_after_past"
    severity = "warning"
    description = "A sitemap URL's unavailable_after date has passed."
    hint = "Remove the directive, or leave the expired URL out of the sitemap."

    def check_page(self, page, run):
        if page.in_sitemap and page.ok and page.expired:
            yield Finding(self.id, page.url, f"robots: {page.robots()}")


class TxtUnavailable(Rule):
    id = "robots.txt_unavailable"
    severity = "error"
    description = "robots.txt answers 5xx or 429, or could not be fetched: crawlers stop crawling the site."
    hint = "Make /robots.txt answer 200 (or 404 for no rules) reliably."

    def finish(self, run):
        status = run.robots_status
        if status is None or status >= 500 or status == 429:
            message = f"/robots.txt answered {status}" if status is not None else "/robots.txt could not be fetched"
            yield Finding(self.id, None, message, detail={"status": status})


RULES = (
    NoindexInSitemap(), BlockedInSitemap(), NoindexBlocked(), Conflict(), NofollowPage(), UnavailableAfterPast(),
    TxtUnavailable(),
)  # fmt: skip
