"""``canonical.*``: the ``rel=canonical`` of a page."""

from __future__ import annotations

from urllib.parse import urljoin, urlsplit

from ..registry import Finding, Rule

FETCHED = frozenset({"render", "http"})


def _judged(page) -> bool:
    return page.head is not None and page.ok


class Missing(Rule):
    id = "canonical.missing"
    severity = "info"
    description = "An indexable page has no canonical."
    hint = "Add a self-referencing canonical (the package emits one when CANONICAL_DOMAIN is set)."

    def check_page(self, page, run):
        if _judged(page) and not page.noindex and not page.head.canonicals:
            yield Finding(self.id, page.url, "no canonical")


class Multiple(Rule):
    id = "canonical.multiple"
    severity = "warning"
    description = "The page has more than one canonical, pointing to different URLs."
    hint = "Keep one canonical: usually the template has one and {% seo_head %} adds another."
    modes = FETCHED

    def check_page(self, page, run):
        if page.head is None or len(page.head.canonicals) < 2:
            return
        targets = {urljoin(page.url, href) for href in page.head.canonicals}
        if len(targets) > 1:
            yield Finding(
                self.id, page.url, f"{len(targets)} different canonicals", detail={"canonicals": sorted(targets)}
            )


class Relative(Rule):
    id = "canonical.relative"
    severity = "info"
    description = "The canonical is not an absolute URL."
    hint = "Use an absolute URL (set CANONICAL_DOMAIN, or build it with request.build_absolute_uri)."

    def check_page(self, page, run):
        raw = page.head.canonical if page.head is not None else None
        if raw and not raw.lower().startswith(("http://", "https://")):
            yield Finding(self.id, page.url, f"canonical {raw}", detail={"canonical": raw})


class Insecure(Rule):
    id = "canonical.insecure"
    severity = "warning"
    description = "The canonical uses http: while the site is served over HTTPS."
    hint = "Point the canonical to the https URL (FORCE_HTTPS_CANONICAL)."

    def check_page(self, page, run):
        if run.secure and page.canonical and page.canonical.lower().startswith("http:"):
            yield Finding(self.id, page.url, f"canonical {page.canonical}", detail={"canonical": page.canonical})


class UnknownHost(Rule):
    id = "canonical.unknown_host"
    severity = "warning"
    description = "The canonical names a host that is not CANONICAL_DOMAIN or in ALLOWED_HOSTS."
    hint = "Point the canonical to CANONICAL_DOMAIN or another host this site serves."

    def check_page(self, page, run):
        if page.canonical and not run.is_internal(page.canonical):
            host = urlsplit(page.canonical).hostname or ""
            yield Finding(self.id, page.url, f"canonical host {host}", detail={"canonical": page.canonical})


class TargetBad(Rule):
    id = "canonical.target_bad"
    severity = "warning"
    description = "The canonical points to a URL that does not answer 200, redirects, or is noindex."
    hint = "Point the canonical to a URL that answers 200 and is indexable."
    modes = FETCHED

    def check_page(self, page, run):
        if not _judged(page) or page.canonical is None or page.canonical_is_self or not run.is_internal(page.canonical):
            return
        target = run.target(page.canonical)
        if target is None or target.status is None:
            return
        if target.status != 200:
            where = f" to {target.location}" if target.location else ""
            problem = f"canonical {page.canonical} answers {target.status}{where}"
        elif target.noindex:
            problem = f"canonical {page.canonical} is noindex"
        else:
            return
        yield Finding(
            self.id, page.url, problem,
            detail={"canonical": page.canonical, "status": target.status, "location": target.location,
                    "noindex": target.noindex},
        )  # fmt: skip


class NotSelfInSitemap(Rule):
    id = "canonical.not_self_in_sitemap"
    severity = "warning"
    description = "A sitemap URL's canonical points to another URL."
    hint = "List only canonical URLs in the sitemap (exclude_cross_host_canonical, include_item())."

    def check_page(self, page, run):
        if page.in_sitemap and _judged(page) and not page.canonical_is_self:
            yield Finding(self.id, page.url, f"canonical {page.canonical}", detail={"canonical": page.canonical})


RULES = (Missing(), Multiple(), Relative(), Insecure(), UnknownHost(), TargetBad(), NotSelfInSitemap())
