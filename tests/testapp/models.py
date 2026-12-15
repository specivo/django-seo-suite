import uuid

from django.db import models

from seo_suite.providers.model_mixin import SeoModelFieldsMixin, SeoModelMixin


class Page(SeoModelMixin, models.Model):
    """Conventional fields: title/description + canonical via get_absolute_url."""

    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    slug = models.SlugField(default="page")

    class Meta:
        app_label = "testapp"

    def get_absolute_url(self):
        return f"/pages/{self.slug}/"


class Category(SeoModelMixin, models.Model):
    """No ``title`` field — title resolves from the ``name`` convention."""

    name = models.CharField(max_length=200)

    class Meta:
        app_label = "testapp"


class MappedArticle(SeoModelMixin, models.Model):
    """Explicit SEO_FIELD_MAP overrides the conventions."""

    headline = models.CharField(max_length=200)
    blurb = models.TextField(blank=True)
    image_url = models.CharField(max_length=300, blank=True)

    SEO_FIELD_MAP = {
        "title": "headline",
        "meta_description": "blurb",
        "og_image": "image_url",
    }

    class Meta:
        app_label = "testapp"


class Product(SeoModelFieldsMixin, models.Model):
    """Editable seo_* columns win; fall back to ``name`` convention."""

    name = models.CharField(max_length=200)

    class Meta:
        app_label = "testapp"


class ExternalDocument(models.Model):
    """A third-party-style model with a UUID primary key (no SEO mixin)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=200)

    class Meta:
        app_label = "testapp"


class ExternalCode(models.Model):
    """A third-party-style model with a string primary key (no SEO mixin)."""

    code = models.CharField(max_length=20, primary_key=True)
    name = models.CharField(max_length=200)

    class Meta:
        app_label = "testapp"


class Listing(models.Model):
    """A plain model (no SEO mixin), like a third-party model; for SeoObject/SeoPath overrides."""

    name = models.CharField(max_length=200)
    slug = models.SlugField(default="listing")

    class Meta:
        app_label = "testapp"

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return f"/listings/{self.slug}/"


class Author(models.Model):
    name = models.CharField(max_length=200)

    class Meta:
        app_label = "testapp"

    def __str__(self):
        return self.name


class Post(SeoModelMixin, models.Model):
    """``Article`` JSON-LD reads ``author``, a related object (one query when not prefetched)."""

    title = models.CharField(max_length=200)
    slug = models.SlugField(default="post")
    author = models.ForeignKey(Author, on_delete=models.CASCADE)

    SEO_SCHEMA_PROFILES = ["Article"]

    class Meta:
        app_label = "testapp"

    def get_absolute_url(self):
        return f"/posts/{self.slug}/"


class ProbeTick(models.Model):
    """The row the performance harness's responsiveness probe reads and updates (tests/perf)."""

    ticks = models.PositiveIntegerField(default=0)

    class Meta:
        app_label = "testapp"


class PerfRecord(models.Model):
    """A generic growing-table row for the performance harness's seeded data sets (tests/perf).

    Shaped like the log tables 0.5.0 adds: a hashed path, a counter and two
    timestamps, no relations.
    """

    path = models.CharField(max_length=500)
    path_hash = models.CharField(max_length=64, db_index=True)
    hits = models.PositiveIntegerField(default=1)
    first_seen = models.DateTimeField()
    last_seen = models.DateTimeField(db_index=True)

    class Meta:
        app_label = "testapp"


# --- proxies and multi-table inheritance (cache invalidation) -----------------


class PageProxy(Page):
    """A proxy of a ``SeoModelMixin`` model: shares the concrete model's cache keys."""

    class Meta:
        proxy = True
        app_label = "testapp"


class ListingProxy(Listing):
    """A proxy of a plain model, for ``OBJECT_MODELS`` cases."""

    class Meta:
        proxy = True
        app_label = "testapp"


class Note(models.Model):
    """A plain model that only gains SEO metadata through a proxy (``SeoNote``)."""

    title = models.CharField(max_length=200)

    class Meta:
        app_label = "testapp"


class SeoNote(SeoModelMixin, Note):
    class Meta:
        proxy = True
        app_label = "testapp"


class Place(SeoModelMixin, models.Model):
    """Multi-table inheritance parent that carries SEO metadata."""

    title = models.CharField(max_length=200)

    class Meta:
        app_label = "testapp"


class Restaurant(Place):
    cuisine = models.CharField(max_length=50, blank=True)

    class Meta:
        app_label = "testapp"


class Venue(models.Model):
    """Plain multi-table inheritance parent, for ``OBJECT_MODELS`` cases."""

    name = models.CharField(max_length=200)

    class Meta:
        app_label = "testapp"


class Theatre(Venue):
    seats = models.PositiveIntegerField(default=0)

    class Meta:
        app_label = "testapp"


class Bistro(Restaurant):
    """Third level: shares its primary key with ``Restaurant`` and ``Place``."""

    class Meta:
        app_label = "testapp"


class Kiosk(Venue):
    """A parent link hidden from reverse relations (``related_name="+"``)."""

    venue_link = models.OneToOneField(
        Venue, on_delete=models.CASCADE, parent_link=True, primary_key=True, related_name="+"
    )

    class Meta:
        app_label = "testapp"


# --- purging tables that grow (seo_suite.maintenance, seo_purge) ---


class PurgeEvent(models.Model):
    """A log row aged by a date (not datetime) field, for the purge helper's tests."""

    day = models.DateField(db_index=True)
    note = models.CharField(max_length=50, blank=True)

    class Meta:
        app_label = "testapp"


class PurgeEventChild(PurgeEvent):
    """Multi-table inheritance: a raw delete would leave its parent rows, so the purge refuses it."""

    extra = models.CharField(max_length=50, blank=True)

    class Meta:
        app_label = "testapp"


# --- sitemaps -------------------------------------------------------------------


class Article(models.Model):
    """A plain model listed by the sitemap tests: ``updated_at`` is indexed, as the docs advise."""

    title = models.CharField(max_length=200)
    slug = models.SlugField(max_length=100)
    updated_at = models.DateTimeField(null=True, blank=True, db_index=True)

    class Meta:
        app_label = "testapp"

    def get_absolute_url(self):
        return f"/articles/{self.slug}/"


class Event(models.Model):
    """Listed with a ``DateField`` lastmod (``modified``) and an explicit non-key ordering."""

    slug = models.SlugField(max_length=100)
    modified = models.DateField(null=True, blank=True)

    class Meta:
        app_label = "testapp"

    def get_absolute_url(self):
        return f"/events/{self.slug}/"


# --- automatic redirects (seo_suite.contrib.redirects) ----------------------------------

from seo_suite.contrib.redirects.mixins import AutoRedirectMixin  # noqa: E402


class AutoSection(models.Model):
    """The parent whose slug is part of an ``AutoArticle`` URL (a foreign key the URL depends on)."""

    slug = models.SlugField()

    class Meta:
        app_label = "testapp"


class AutoArticle(AutoRedirectMixin, models.Model):
    """Opted in with the mixin: slug and section change the URL; only published articles are live."""

    slug = models.CharField(max_length=200)
    status = models.CharField(max_length=10, default="published")
    section = models.ForeignKey(AutoSection, null=True, blank=True, on_delete=models.SET_NULL)
    site = models.PositiveIntegerField(null=True, blank=True)
    title = models.CharField(max_length=200, blank=True)

    seo_redirect_fields = ("slug", "section")

    class Meta:
        app_label = "testapp"

    def get_absolute_url(self):
        if self.slug == "boom":
            raise RuntimeError("broken get_absolute_url")
        prefix = f"/{self.section.slug}" if self.section_id else ""
        return f"{prefix}/articles/{self.slug}/"

    def seo_is_live(self) -> bool:
        return self.status == "published"

    def seo_redirect_site_id(self):
        return self.site


class AutoArticleProxy(AutoArticle):
    class Meta:
        proxy = True
        app_label = "testapp"


class AutoFeature(AutoArticle):
    """Multi-table child of a mixin model: tracked through the inherited ``save()``."""

    badge = models.CharField(max_length=20, blank=True)

    class Meta:
        app_label = "testapp"


class RegisteredDoc(models.Model):
    """Opted in with ``register_auto_redirects`` (see ``apps.py``), as a third-party model would be."""

    slug = models.CharField(max_length=200)
    public = models.BooleanField(default=True)

    class Meta:
        app_label = "testapp"

    def get_absolute_url(self):
        return f"/docs/{self.slug}/"


# --- sitemap images -------------------------------------------------------------


class ArticlePhoto(models.Model):
    """A gallery row of an ``Article``: read through ``entry_prefetch_related = ("photos",)``."""

    article = models.ForeignKey(Article, on_delete=models.CASCADE, related_name="photos")
    image = models.FileField(upload_to="photos/", max_length=500)

    class Meta:
        app_label = "testapp"


class Gallery(models.Model):
    """A model with a ``cover`` file field, read by ``SeoSitemap``'s default ``image_fields``."""

    slug = models.SlugField(max_length=100)
    cover = models.FileField(upload_to="covers/", max_length=500, blank=True)

    class Meta:
        app_label = "testapp"

    def get_absolute_url(self):
        return f"/galleries/{self.slug}/"


# --- sitemap videos -------------------------------------------------------------


class ArticleVideo(models.Model):
    """A video row of an ``Article``: read through ``entry_prefetch_related = ("videos",)``.

    No cascade and no constraint, so deleting an ``Article`` costs the same queries as
    before this model existed (other tests count them).
    """

    article = models.ForeignKey(Article, on_delete=models.DO_NOTHING, db_constraint=False, related_name="videos")
    title = models.CharField(max_length=200)
    description = models.TextField()
    thumbnail = models.FileField(upload_to="thumbs/", max_length=500)
    file = models.FileField(upload_to="videos/", max_length=500, blank=True)
    player_url = models.CharField(max_length=500, blank=True)
    duration = models.PositiveIntegerField(null=True, blank=True)
    published_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        app_label = "testapp"

    def sitemap_video(self):
        from seo_suite.sitemaps import SitemapVideo

        return SitemapVideo(
            thumbnail_loc=self.thumbnail,
            title=self.title,
            description=self.description,
            content_loc=self.file,
            player_loc=self.player_url,
            duration=self.duration,
            publication_date=self.published_at,
        )


# --- sitemap news -----------------------------------------------------------------


class NewsArticle(models.Model):
    """An article listed by ``NewsSitemap``: ``published_at`` is indexed, as the docs advise."""

    title = models.CharField(max_length=200)
    slug = models.SlugField(max_length=100)
    published_at = models.DateTimeField(null=True, blank=True, db_index=True)
    updated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        app_label = "testapp"

    def __str__(self):
        return self.title

    def get_absolute_url(self):
        return f"/news/{self.slug}/"
