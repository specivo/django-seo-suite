# django-seo-suite

[![CI](https://github.com/specivo/django-seo-suite/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/specivo/django-seo-suite/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/django-seo-suite)](https://pypi.org/project/django-seo-suite/)
[![Python](https://img.shields.io/pypi/pyversions/django-seo-suite)](https://pypi.org/project/django-seo-suite/)
[![Django](https://img.shields.io/pypi/frameworkversions/django/django-seo-suite)](https://pypi.org/project/django-seo-suite/)
[![License](https://img.shields.io/pypi/l/django-seo-suite)](https://github.com/specivo/django-seo-suite/blob/main/LICENSE)
[![Docs](https://img.shields.io/badge/docs-specivo.io-c49a3c)](https://specivo.io/docs/django-seo-suite/)

A lightweight, extensible **SEO metadata layer for Django**. It gives any project
one consistent way to attach and render the full set of SEO attributes —
`<title>`, `<h1>`, meta description/keywords/robots, canonical URL, hreflang
alternates, JSON-LD schema and Open Graph / Twitter cards — across models,
class-based views (including listing and model-less views), and even third-party
models you can't edit.

- **No required apps.** The core ships two tables (the versioned `robots.txt`
  history and the admin preferences) and works without `django.contrib.sites`
  (detected at runtime).
- **One dependency:** Django 5.2+ (tested with 5.2, 6.0 and 6.1). Python 3.11+.
- **Multi-provider resolver.** Metadata is merged from several sources by a clear
  precedence, then rendered by template tags.
- **Built for extension.** A separate package can add capability through stable,
  documented hooks — no forking, no monkeypatching.
- **Checks its own configuration.** `manage.py check` reports settings that would
  otherwise fail silently.

Technical SEO beyond metadata, each part off until you configure it:

- **Redirects and a 404 log** (`seo_suite.contrib.redirects`): rules kept in the
  admin, automatic redirects when an object's URL changes, CSV/JSON Lines import
  and export, and a privacy-friendly 404 log to find missing redirects.
- **Indexing control**: a non-production indexing guard, `X-Robots-Tag` headers by
  path or view, structured robots directives, AI crawler presets for robots.txt and
  site-verification meta tags.
- **Sitemaps**: indexes, explicit exclusions, image, video and news entries, hidden
  sitemaps for search consoles only, static builds, and `seo_sitemap explain` /
  `coverage` to see why a URL is in or out.
- **IndexNow** (`seo_suite.contrib.indexnow`): tell Bing and the other IndexNow
  engines which public URLs changed, from a small queue sent by cron.
- **Headless frontends**: resolved metadata as plain JSON data and an opt-in
  endpoint.
- **`seo_check`**: finds technical SEO mistakes in your pages' output (titles,
  canonicals, robots, hreflang, sitemaps, JSON-LD, broken links) and can gate a
  deploy. `seo_snapshot`, `seo_compare` and `seo_pin` compare a site's output
  before and after adopting the package.
- **Built for shared hosting**: no task queue needed; tables that grow are capped
  and purged in short batches by `seo_purge`.

Full documentation: <https://specivo.io/docs/django-seo-suite/>. The project is in
alpha: minor releases may change behaviour, and every such change is listed with
upgrade steps in [CHANGELOG.md](CHANGELOG.md).

## Install

```bash
pip install django-seo-suite
```

```python
# settings.py
INSTALLED_APPS = [
    # ...
    "seo_suite",
    # optional, admin-editable overrides:
    "seo_suite.contrib.seopath",     # SEO keyed by URL path
    "seo_suite.contrib.seoobject",   # SEO for third-party models (uses ContentTypes)
]

TEMPLATES = [{
    # ...
    "OPTIONS": {"context_processors": [
        "django.template.context_processors.request",
        "seo_suite.context.seo",     # enables {% seo_head %} everywhere
    ]},
}]
```

Then run migrations (the core app's migrations create the `robots.txt` and
preferences tables):

```bash
python manage.py migrate
```

When upgrading, read the release's "Upgrading from" notes in
[CHANGELOG.md](CHANGELOG.md) first: a release may add migrations that stop with a
list of rows to fix before they change anything.

## Quickstart

**On a model you own:**

```python
from django.db import models
from seo_suite.mixins import SeoModelMixin

class Article(SeoModelMixin, models.Model):
    title = models.CharField(max_length=200)
    summary = models.TextField()
    cover = models.ImageField(upload_to="covers/")
    slug = models.SlugField()

    SEO_FIELD_MAP = {"meta_description": "summary", "og_image": "cover"}
    SEO_SCHEMA_PROFILES = ["Article", "BreadcrumbList"]

    def get_absolute_url(self):
        return f"/articles/{self.slug}/"
```

`title`/`description`/`image` fall back to conventional field names automatically;
`SEO_FIELD_MAP` overrides them; `get_absolute_url` becomes the canonical URL.

**On a view:**

```python
from django.views.generic import DetailView, ListView
from seo_suite.mixins import SeoViewMixin, SeoListViewMixin

class ArticleDetail(SeoViewMixin, DetailView):
    model = Article
    # the object's metadata is used automatically; view attrs override it

class ArticleList(SeoListViewMixin, ListView):     # model-less views work too
    model = Article
    seo_title = "All Articles"                     # becomes "All Articles – Page 2" when paginated
```

**In your base template:**

```django
{% load seo_suite %}
<head>
  {% seo_head %}            {# title, meta, canonical, hreflang, OG, Twitter, JSON-LD #}
</head>
```

Need finer control? Use the granular tags: `{% seo_title %}`, `{% seo_meta %}`,
`{% seo_canonical %}`, `{% seo_hreflang %}`, `{% seo_opengraph %}`,
`{% seo_twitter %}`, `{% seo_jsonld %}`, `{% seo_extra_head %}`. Every partial in
`templates/seo_suite/` is overridable by shipping your own.

## How resolution works

Metadata is merged from lowest to highest precedence (higher wins per field;
JSON-LD and extra-head fragments accumulate):

| Precedence | Source |
|-----------:|--------|
| 10 | `SEO_SUITE["DEFAULTS"]` (global) |
| 20 | `SEO_SUITE["SITE_DEFAULTS"][site_id]` |
| 30 | `seopath.SeoPath` row matching the URL path *(optional app)* |
| 40 | the object's `get_seo_metadata()` (model mixin) or `seoobject` row |
| 50 | the view's `get_seo_metadata()` / `seo_*` attributes |

A field left "unset" defers to lower precedence; an explicit `None`/`""` wins and
renders nothing.

## JSON-LD schema library

Enable ready-made schema.org profiles declaratively — no template editing:

```python
class FaqPage(SeoModelMixin, models.Model):
    SEO_SCHEMA_PROFILES = ["WebPage", "FAQPage"]
    def get_faqs(self):
        return [{"question": "…", "answer": "…"}]
```

Built-in profiles: `WebPage`, `WebSite`, `Organization`, `Person`, `BreadcrumbList`,
`Article`, `FAQPage`, `Product`. An object can supply or override fields via
`get_schema_data(key, context)`. Google stopped showing FAQ rich results on
7 May 2026; `FAQPage` remains valid Schema.org output.

Meta keywords is a legacy field that Google ignores, and the `noarchive` robots
directive has no effect in Google. Both are still rendered when you set them.

## Sitemaps & hreflang

```python
from seo_suite.sitemaps import SeoSitemap

class ArticleSitemap(SeoSitemap):
    i18n = True
    alternates = True
    x_default = True
    def items(self):
        return Article.objects.all()
```

`SeoSitemap` sets each `<loc>` to the item's resolved canonical, so the sitemap
URL matches `rel="canonical"`, and leaves out items whose `robots` says `noindex`
(`exclude_noindex = False` keeps them). Two exceptions: a canonical set only on a
view does not reach the sitemap, and a canonical on another host is replaced by
the item's own URL. On a multi-site project each site's sitemap uses that site's
rules. For on-page alternates,
`seo_suite.hreflang.build_hreflang_alternates(path, request)` produces the same
`LANGUAGES`-driven set the sitemap uses.

## Versioned robots.txt

Serve `robots.txt` from the database with a full version history, so a traffic
regression can be traced to a specific change. Add the route to your root urlconf:

```python
# urls.py
urlpatterns = [
    # ...
    path("", include("seo_suite.urls")),   # serves /robots.txt
]
```

Then manage versions in the Django admin. Adding a version (the form is pre-filled
with the current live content) **publishes it on save**; the version it replaces is
kept as a read-only history row. To roll back, run the **"Roll back"** action on an
earlier version (it needs the change permission). Exactly one version is live per
site, and version numbers are unique per site, both enforced at the database
level. Every version records `created_at`, `activated_at`, and the author, so the
admin changelist is a timeline you can line up against your analytics. When no
version is active, the view serves `SEO_SUITE["ROBOTS_TXT_FALLBACK"]`;
`SEO_SUITE["ROBOTS_SITEMAP_URLS"]` are appended as `Sitemap:` lines.

## Settings (`SEO_SUITE`)

| Key | Default | Purpose |
|-----|---------|---------|
| `RESOLVER_CLASS` | `seo_suite.resolver.Resolver` | swap the resolver |
| `SITE_ID_RESOLVER` | `None` | custom current-site callable |
| `DEFAULTS` | `{robots, og.type, ...}` | global metadata seed |
| `SITE_DEFAULTS` | `{}` | per-site metadata seed |
| `CANONICAL_DOMAIN` / `FORCE_HTTPS_CANONICAL` | `None` / `True` | host and scheme of every absolute URL (canonical, social images, JSON-LD, hreflang, `Sitemap:` lines) |
| `LIST_CANONICAL_INCLUDES_PAGE` | `True` | paginated-list canonical policy |
| `HREFLANG_X_DEFAULT` | `True` | emit `x-default` |
| `CACHE_TTL` | `0` | cache resolved metadata of `SeoModelMixin` and `OBJECT_MODELS` objects (0 = off) |
| `CACHE_BACKEND` | `"default"` | Django cache alias |
| `CACHE_KEY_PREFIX` | `"seosuite:v1"` | prefix of every cache key |
| `OBJECT_MODELS` | `[]` | allowlist `"app.model"` for `seoobject` |
| `DEFAULT_SCHEMA_PROFILES` | `[]` | profiles applied site-wide |
| `JSONLD_SERIALIZER` | `seo_suite.schema.default_serializer` | swap JSON-LD serialization |
| `ADMIN_GROUP_APPS` | `True` | show core and contrib apps as one admin section |
| `ROBOTS_TXT_FALLBACK` | `"User-agent: *\nAllow: /"` | served when no robots.txt version is active |
| `ROBOTS_SITEMAP_URLS` | `[]` | URLs appended to robots.txt as `Sitemap:` lines |
| `ROBOTS_CACHE_TTL` | `0` | cache served robots.txt (0 = off) |

## System checks

`python manage.py check` (and every `runserver` or `migrate`) validates the
`SEO_SUITE` settings, so a typo fails loudly instead of being ignored:

| ID | Reports |
|----|---------|
| `seo_suite.E001` | `RESOLVER_CLASS` is not a usable resolver class |
| `seo_suite.E002` | a callable setting (e.g. `SITE_ID_RESOLVER`) cannot be imported |
| `seo_suite.E003` | `CACHE_BACKEND` is not an alias in `CACHES` |
| `seo_suite.E004` | `OBJECT_MODELS` names a model that is not installed |
| `seo_suite.E005` | `seoobject` is installed without `django.contrib.contenttypes` |
| `seo_suite.E006` | `DEFAULTS` or `SITE_DEFAULTS` has a key that is not a metadata field |
| `seo_suite.W001` | no template engine has the `seo_suite.context.seo` context processor |
| `seo_suite.W002` | `OBJECT_MODELS` is set but `seoobject` is not installed |
| `seo_suite.W003` | an `OBJECT_MODELS` entry has no integer primary key |
| `seo_suite.W004` | `SEO_SUITE` has a key the package does not know (a likely typo) |
| `seo_suite.W005` | `DEFAULT_SCHEMA_PROFILES` names a profile that is not registered |
| `seo_suite.W006` | caching is on but the cache backend is `DummyCache` |

Each 0.5.0 feature adds its own checks (IDs 010–059, grouped by area). Silence one
with Django's `SILENCED_SYSTEM_CHECKS`. The installation guide of the
documentation lists every check and how to fix it.

## Extending the suite (public contract)

These are versioned, stable APIs that your own code or an extension package may rely on:

- **Registries** — `provider_registry.register(provider, priority=…)`,
  `renderer_registry.register(name, callable)`.
- **Swappable classes** — `SEO_SUITE["RESOLVER_CLASS"]`, `["JSONLD_SERIALIZER"]`.
  `Resolver` builds each layer in its own hook (`get_global_layer`,
  `get_site_layer`, `get_provider_layers`, `get_object_layer`, `get_view_layer`),
  so a subclass can replace one layer.
- **Signals** — `seo_metadata_resolved` (receivers may change the metadata, e.g.
  `metadata.title = …`), `seo_cache_invalidate`, `seo_head_rendering`. A receiver
  or head renderer that raises is logged and skipped; the page still renders.
- **Schema profiles** — `schema_registry.register(profile)` with namespaced keys.
- **Abstract models** — `AbstractSeoPath`, `AbstractSeoObject`, `AbstractSeoColumns`,
  `SeoColumnsMixin`.
- **Autodiscovery** — ship a top-level `seo_extensions.py` (imported at startup)
  or publish an entry point in the `seo_suite.extensions` group (target: a module
  or a zero-argument function).
- **Templates** — override any `templates/seo_suite/*` partial.

Everything imports from one surface, `seo_suite.extension` (see its `__all__`):

```python
# my_extension/seo_extensions.py
from seo_suite.extension import (
    PRECEDENCE_PATH,
    Provider,
    SchemaProfile,
    SeoMetadata,
    provider_registry,
    schema_registry,
)

class MyProvider(Provider):
    priority = 35
    def provide(self, context):
        return SeoMetadata.partial(meta_description="…")

provider_registry.register(MyProvider())
```

```python
# my_extension/models.py (model base classes load lazily, after app setup)
from django.db import models

from seo_suite.extension import AbstractSeoPath

class CampaignPath(AbstractSeoPath):
    campaign = models.CharField(max_length=50)
```

## Development

```bash
pip install -e ".[dev]"
pytest                                   # contrib apps on, sites off
SEO_SUITE_TEST_SITES=1 pytest            # sites framework on
SEO_SUITE_TEST_NO_CONTRIB=1 pytest       # core only
SEO_SUITE_TEST_PRO=1 pytest              # with a fake extension package
ruff check seo_suite tests scripts      # lint, including the complexity limits
ruff format seo_suite tests scripts     # code style (CI runs it with --check)
tox                                      # full Python × Django matrix
sh scripts/check-action-pins.sh          # every GitHub Action pinned by commit SHA
uvx complexipy seo_suite --failed        # functions above cognitive complexity 15
uv run --no-project --with "complexipy>=9,<10" python scripts/complexity_diff.py --base main
```

### Other databases

The suite runs on in-memory SQLite. `SEO_SUITE_TEST_DATABASE_URL` points it at
another database; the driver is installed for the test run only:

| URL | Database | Driver |
|-----|----------|--------|
| `sqlite:///path/to/file.sqlite3` | SQLite in a file (journal mode `DELETE`); `sqlite:////abs/path` for an absolute path | none |
| `sqlite:///path/to/file.sqlite3?journal_mode=wal` | SQLite in a file, WAL | none |
| `postgres://user:pass@host:5432/name` | PostgreSQL | `psycopg[binary]` |
| `mysql://user:pass@127.0.0.1:3306/name` | MySQL or MariaDB, `utf8mb4` | `mysqlclient` |

CI runs the default and the sites variants on PostgreSQL 17 and MySQL 8.4;
file-based SQLite and MariaDB are tested locally. The SQLite file is deleted
and recreated by every run. The PostgreSQL, MySQL and
MariaDB user must be allowed to create and drop the `test_<name>` database.

`scripts/test-databases.sh` runs the default and the sites variants on each
database. MySQL 8.4 and MariaDB 10.11 run in throwaway Docker containers
(`djseo-test-mysql` on port 33306, `djseo-test-mariadb` on 33307, data in tmpfs),
started one at a time and removed when the run ends; PostgreSQL runs only when
`SEO_SUITE_TEST_POSTGRES_URL` names an existing server:

```bash
PYTHON=.venv/bin/python sh scripts/test-databases.sh                      # every database
sh scripts/test-databases.sh sqlitewal mariadb                             # some of them
sh scripts/test-databases.sh mysql -- tox -e db-py312-dj61-mysql           # any command, per database
SEO_SUITE_TEST_MYSQL_PORT=43306 sh scripts/test-databases.sh mysql         # another host port
```

The tox environments `db-py312-dj61-{sqlitefile,sqlitewal,postgres,mysql,mariadb}`
do the same with their own virtualenv and drivers; for the server databases
they read `SEO_SUITE_TEST_{POSTGRES,MYSQL,MARIADB}_URL` (defaults match the
script's ports). `mysqlclient` builds from source on macOS: install the MySQL
client libraries (`brew install mysql-client`) and set
`PKG_CONFIG_PATH=$(brew --prefix mysql-client)/lib/pkgconfig`.

Django's minimum server versions: MySQL 8.0.11 (Django 5.2, 6.0), 8.4 (6.1);
MariaDB 10.5 (5.2), 10.6 (6.0), 10.11 (6.1).

### Performance tests

`tests/perf/` holds local performance tests, marked `perf` and deselected by
default, so `pytest` alone never runs them. They need a database file or
server (they skip on in-memory SQLite) and are not run in CI:

```bash
SEO_SUITE_TEST_DATABASE_URL="sqlite:///perf.sqlite3?journal_mode=wal" \
    .venv/bin/python -m pytest -m perf tests/perf -q
sh scripts/test-databases.sh mysql -- .venv/bin/python -m pytest -m perf tests/perf -q
```

`SEO_SUITE_PERF_SIZE` selects the data size: `small` (default), `large`, or a
row count for every data set (`SEO_SUITE_PERF_SIZE=2000` for a quick smoke
run). Data sets are seeded, so every run builds the same rows. The helpers are
in `tests/perf/harness.py` (`time_rounds`, `count_queries`, `peak_memory`,
`ResponsivenessProbe`) and `tests/perf/data.py` (standard sizes, `bulk_seed`
and row generators); a run ends with a table of its measurements.

### Complexity limits

Lint fails on a function in `seo_suite/` or `scripts/` that goes over any of these
(tests are exempt):

| Rule | Limit |
|------|-------|
| `C901` cyclomatic complexity (mccabe) | 15 |
| `PLR0911` return statements | 6 |
| `PLR0912` branches | 12 |
| `PLR0913` arguments | 5 |
| `PLR0915` statements | 50 |

Split a function that goes over into named steps rather than adding a `noqa`;
new code takes no complexity `noqa`.

Cognitive complexity (complexipy, limit 15) is reported, not enforced: CI lists
the functions above it in the job summary and, on a pull request, what the change
made worse. `scripts/complexity_diff.py` gives the same change report locally: the
functions above 15 that are new or more complex, new complexity `noqa` markers, and
modules over 800 lines that grew. It compares against `--base` (default: the newest
local `release/*` branch) and always exits 0.

Every remote action in `.github/workflows/` is pinned by full commit SHA with the
release in a comment, e.g. `uses: actions/checkout@<40-hex SHA> # v7.0.1`; CI rejects
anything else. To update an action, resolve the release tag to its commit
(`gh api repos/<owner>/<repo>/git/ref/tags/<tag>`; for an annotated tag, follow it with
`gh api repos/<owner>/<repo>/git/tags/<sha>`) and change the SHA and the comment together.

## License

MIT.
