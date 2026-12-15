"""Sitemap sections of the test project (``SEO_SUITE["SITEMAPS"]`` in the sitemap tests)."""

from seo_suite.sitemaps import SeoSitemap

from .models import Article, Event


class ArticleSitemap(SeoSitemap):
    def items(self):
        return Article.objects.all()


class EventSitemap(SeoSitemap):
    def items(self):
        return Event.objects.order_by("slug")


class BrokenSitemap(SeoSitemap):
    def items(self):
        raise RuntimeError("broken section")
