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
