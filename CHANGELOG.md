# Changelog

All notable changes to this project are documented in this file. The format is
based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project
follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- `seo_suite.extension` is now the complete public import surface, with an
  `__all__`. New re-exports: `FinalizedSeoMetadata`, `BaseResolver`, `Resolver`,
  `get_resolver`, `SchemaProfile`, `schema_registry`, `build_profiles`, and,
  loaded lazily on first access, the model bases `SeoColumnsMixin`,
  `AbstractSeoColumns`, `AbstractSeoPath` and `AbstractSeoObject`.
- `AbstractSeoPath` and `AbstractSeoObject` moved to
  `seo_suite/contrib/seopath/abstract.py` and `seo_suite/contrib/seoobject/abstract.py`,
  so they can be subclassed without installing the contrib apps. The old
  `…models` import paths still work; no migration changes.
- Resolver layer hooks: `Resolver.collect_layers` now calls `get_global_layer`,
  `get_site_layer`, `get_provider_layers`, `get_object_layer` and
  `get_view_layer`. Override one of them in a `RESOLVER_CLASS` subclass to
  change a single layer. Layer order and output are unchanged.
- System checks for misconfiguration, run by `manage.py check` (filter with
  `--tag seo_suite`): errors `seo_suite.E001`–`E006` (unusable `RESOLVER_CLASS`,
  `JSONLD_SERIALIZER` or `SITE_ID_RESOLVER`; unknown `CACHE_BACKEND` alias while
  caching is on; `OBJECT_MODELS` entries that are not installed models;
  `contrib.seoobject` without `django.contrib.contenttypes`; `DEFAULTS` /
  `SITE_DEFAULTS` keys that are not `SeoMetadata` fields) and warnings
  `seo_suite.W001`–`W006` (no `seo_suite.context.seo` context processor;
  `OBJECT_MODELS` without `contrib.seoobject`; non-integer primary keys in
  `OBJECT_MODELS`; unknown `SEO_SUITE` keys; unregistered
  `DEFAULT_SCHEMA_PROFILES` keys; caching on a `DummyCache`).
- User-facing strings are marked for translation: model and field verbose
  names and help texts, app names, the admin section name, the robots.txt admin
  texts and messages, the `seopath` admin fieldset titles, and the
  `SeoListViewMixin` page suffix ("%(title)s – Page %(page)s"). No catalogs ship
  yet; the English output and the migrations are unchanged. The wheel now
  includes `seo_suite/locale/*/LC_MESSAGES/*` once catalogs exist.

### Changed
- `FinalizedSeoMetadata` is no longer frozen, so `seo_metadata_resolved`
  receivers can set fields such as `metadata.title` (as documented). The change
  never reaches the resolution cache. `SeoMetadata` stays frozen.
- `seo_metadata_resolved` and `seo_head_rendering` are dispatched with
  `send_robust`: a raising receiver is logged on the `seo_suite` logger at ERROR
  level and the page still renders. A raising head renderer is now logged too
  (it was skipped silently).

### Fixed
- `DEFAULT_SCHEMA_PROFILES` now takes effect (it was documented but never read):
  the listed profiles are built at the global defaults layer (priority 10) and
  appear on every page next to per-model and per-view JSON-LD. A key that the
  page's object (`SEO_SCHEMA_PROFILES`) or view (`seo_schema_profiles`) already
  lists is skipped, so the block is not emitted twice. **Projects that set this
  setting will see new JSON-LD blocks after upgrading.**
- `get_resolver()` rebuilds its instance when `RESOLVER_CLASS` changes from a
  subclass back to its base class.
- A custom `JSONLD_SERIALIZER` that returns a plain `str` is no longer
  HTML-escaped into `&quot;` inside the `<script>` element; `<`, `>` and `&` are
  escaped to `\u` forms and the result marked safe, as with the default.
- `get_schema_data` / `get_schema_image` hooks: the arity is decided from the
  signature instead of retrying on `TypeError`, so a `TypeError` raised inside a
  two-argument hook no longer calls it a second time. Hook errors are logged.
- An entry point in `seo_suite.extensions` that names a class is skipped with a
  warning instead of being instantiated.
- Docstrings: renderers and `seo_head_rendering` receivers get `request`, not
  `context`; `seo_metadata_resolved` kwargs are listed correctly.

## [0.3.0] - 2026-06-12

### Added
- The admin index now renders core and the optional contrib apps (`seopath` /
  `seoobject`) as a single **SEO Suite** section instead of separate boxes. Wraps
  the default admin site's `get_app_list` at startup, independent of the admin's
  URL path. Disable with `SEO_SUITE["ADMIN_GROUP_APPS"] = False`; for a custom
  `AdminSite`, call `seo_suite.admin_grouping.install_app_grouping(site)`.

## [0.2.0] - 2026-06-09

### Added
- Optional `get_schema_image(key, context)` hook on objects. When present, its
  return value is used verbatim as a schema-profile's `image` field — a string,
  a schema.org `ImageObject` dict (e.g. `contentUrl` + `thumbnailUrl` + `width`/
  `height`), or a list of either. The `key` argument acts as a per-profile
  switch (return `None` to fall back to the convention bare-string or skip).
  Runs at resolve time, so the output rides the object resolution cache when
  `CACHE_TTL` is enabled. Fully backward compatible: with no hook, output is
  unchanged.

## [0.1.1] - 2026-06-06

### Added
- Official support for **Django 6.0**. The test suite passes unchanged on 6.0; CI now
  runs against the latest release of each supported Django line (4.2, 5.2, 6.0) rather
  than every 5.x minor.

### Changed
- Trove classifiers now advertise Django 4.2, 5.2, and 6.0 (the latest of each major
  series). The supported range is unchanged: Django 4.2+.

## [0.1.0] - 2026-06-06

Initial release.

### Added

- Core SEO metadata layer: a `SeoMetadata` value object resolved by a multi-provider
  `Resolver` (global → site → path → object → view precedence) and rendered into the
  document head by template tags. Sites-framework-optional and database-agnostic.
- Model and view mixins: `SeoModelMixin`, `SeoModelFieldsMixin`, `SeoViewMixin`,
  `SeoListViewMixin` (the core app ships no models of its own except robots.txt below).
- Template tags: `{% seo_head %}` plus the granular `{% seo_title %}`, `{% seo_meta %}`,
  `{% seo_canonical %}`, `{% seo_hreflang %}`, `{% seo_opengraph %}`, `{% seo_twitter %}`,
  `{% seo_jsonld %}`, `{% seo_extra_head %}`. All partials are overridable.
- JSON-LD schema profile library (`WebPage`, `WebSite`, `Organization`, `Person`,
  `BreadcrumbList`, `Article`, `FAQPage`, `Product`), enabled declaratively via
  `SEO_SCHEMA_PROFILES`.
- Open Graph and Twitter card output, auto-populated from page metadata and overridable.
- Sitemap integration (`SeoSitemap`, keeping `<loc>` equal to the canonical) and an
  hreflang helper (`build_hreflang_alternates`).
- Optional caching of resolved metadata with generation-counter invalidation.
- Extension points (semver-governed): provider/renderer/schema registries, swappable
  classes via import-string settings, signals, abstract base models, and
  `seo_extensions.py` autodiscovery plus the `seo_suite.extensions` entry-point group.
- Optional contrib apps: `seo_suite.contrib.seopath` (admin-editable SEO keyed by URL)
  and `seo_suite.contrib.seoobject` (SEO for third-party models via a generic relation,
  gated by an allowlist; the only place ContentTypes are used).
- Versioned `robots.txt`: database-backed history with exactly one active version per
  site (enforced by a unique constraint), a save-to-publish admin workflow with
  rollback, and an optional `Sitemap:` directive list. Served at `/robots.txt`.

### Requirements

- Django 4.2+ and Python 3.10+. The only hard dependency is Django.

[Unreleased]: https://github.com/specivo/django-seo-suite/compare/v0.1.1...HEAD
[0.1.1]: https://github.com/specivo/django-seo-suite/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/specivo/django-seo-suite/releases/tag/v0.1.0
