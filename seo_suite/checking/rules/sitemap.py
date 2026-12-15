"""``sitemap.*``: what the sitemap lists, and what it leaves out."""

from __future__ import annotations

from ..registry import Finding, Rule


class MissingIndexable(Rule):
    id = "sitemap.missing_indexable"
    severity = "info"
    description = "An indexable 200 URL from another source is in no sitemap."
    hint = "Add it to a sitemap section, or noindex it if it should not be found."

    def check_page(self, page, run):
        if run.sitemaps_known and page.in_sitemap is False and "sitemaps" not in page.origins and page.indexable:
            yield Finding(self.id, page.url, f"listed by {', '.join(sorted(page.origins)) or 'another source'} only")


class NotCanonicalHost(Rule):
    id = "sitemap.url_not_canonical_host"
    severity = "warning"
    description = "Sitemap <loc> URLs name the Site's domain, which is neither CANONICAL_DOMAIN nor the checked host."
    hint = "Set the Site's domain (django.contrib.sites) to the canonical host, or override the sitemap's domain."

    def check_page(self, page, run):
        from ...conf import get_settings

        listed = (page.listed_host or "").lower()
        allowed = {run.host.lower(), str(get_settings().get("CANONICAL_DOMAIN") or "").lower()}
        if page.in_sitemap and listed and listed not in allowed:
            yield Finding(self.id, page.url, f"<loc> on {page.listed_host}", detail={"host": page.listed_host})


RULES = (MissingIndexable(), NotCanonicalHost())
