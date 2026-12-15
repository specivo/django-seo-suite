# Changelog

All notable changes to this project are documented in this file. The format is
based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project
follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- `seo_suite.canonical.absolutize(url, context)`: makes a URL absolute with the
  canonical rules; leaves empty, non-string and `data:` values unchanged.
- `Context.extra["skip_schema"]`: when true, `SeoModelMixin` and `SeoViewMixin`
  build no JSON-LD.

### Changed
- CI now also runs the suite against PostgreSQL 17, checks that migrations are
  up to date, and fails on deprecation warnings on the newest Python/Django
  pair. The tox flag environments (`sites`, `nocontrib`, `pro`) cover every
  Django line. Set `SEO_SUITE_TEST_DATABASE_URL=postgres://...` to run the
  test suite against PostgreSQL locally.
- The build backend floor is now `setuptools>=62.3`, needed for the recursive
  package-data glob.
- Every GitHub Action in the CI and publish workflows is pinned by full commit
  SHA (version in a comment) instead of a moving tag or branch; the publish
  workflow moves to the current releases (`checkout` v7.0.1, `setup-python`
  v7.1.0, `upload-artifact` v7.0.2, `download-artifact` v8.0.2,
  `gh-action-pypi-publish` v1.14.3). A new lint step,
  `scripts/check-action-pins.sh`, fails CI on any unpinned `uses:`.
- Lint enforces complexity limits: ruff `C901` (mccabe, 15) and `PLR09` (at most
  6 returns, 12 branches, 5 arguments, 50 statements per function), tests
  exempt; `scripts/` is linted too. A new CI job lists functions above
  cognitive complexity 15 (complexipy) in the job summary and never fails the
  build; on pull requests it adds `scripts/complexity_diff.py`'s report of what
  the change made worse.
- The row-selection score shared by both contrib providers is now
  `seo_suite.contrib.base.rule_specificity(row, site_id, lang)`; the private
  `PathProvider._specificity` / `ObjectProvider._specificity` and
  `ObjectProvider._is_allowlisted` are gone (`seo_suite.cache.is_allowlisted`
  replaces the latter).
- `FinalizedSeoMetadata` is no longer frozen, so `seo_metadata_resolved`
  receivers can set fields such as `metadata.title` (as documented). The change
  never reaches the resolution cache. `SeoMetadata` stays frozen.
- `seo_metadata_resolved` and `seo_head_rendering` are dispatched with
  `send_robust`: a raising receiver is logged on the `seo_suite` logger at ERROR
  level and the page still renders. A raising head renderer is now logged too
  (it was skipped silently).
- **Behaviour change:** `og:image`, `twitter:image` and `og:url` are now
  absolute URLs (`/media/a.png` becomes `https://<host>/media/a.png`), built
  with `CANONICAL_DOMAIN`, else the request host. Absolute values keep their
  host. Without a request and without `CANONICAL_DOMAIN` they stay relative.
- **Behaviour change:** `SeoSitemap` leaves out items whose resolved `robots`
  contains `noindex` (or `none`). Set `exclude_noindex = False` on the sitemap
  class to keep them.

### Removed
- The unused `seo_suite.providers.ProviderResult` dataclass. Nothing in the
  package produced or consumed it; use `Provider.cacheable` instead.

### Fixed
- Cache generation counters (per object and for `robots.txt`) no longer expire
  with the cache backend's default timeout. They are stored without a timeout
  and seeded with the current time, so a counter recreated after eviction never
  matches an old entry again. Before, an edit made after the counter expired
  could keep serving the pre-edit metadata or `robots.txt` body for a full TTL.
- Cache invalidation now runs when the surrounding transaction commits
  (`transaction.on_commit`), for model saves/deletes, `seo_cache_invalidate`
  and `RobotsTxt.activate()`. A concurrent request can no longer cache
  pre-commit data under the new generation, and a rolled-back save
  invalidates nothing.
- Saving or deleting a `SeoObject` row invalidates the cached resolution of its
  target; saving or deleting a `SeoPath` row invalidates all cached
  resolutions (a global paths counter is part of every key). Projects with
  their own concrete `AbstractSeoObject` / `AbstractSeoPath` subclass can wire
  them with `connect_object_rule_invalidation(model)` /
  `connect_path_rule_invalidation(model)`, exported from `seo_suite.extension`
  together with `invalidate`, `invalidate_instance`, `invalidate_paths` and
  `paths_generation`.
- Only objects that can be invalidated are cached: `SeoModelMixin` instances
  and models listed in `OBJECT_MODELS`. Saving or deleting an allowlisted
  model's instance now invalidates its cached resolution; other objects are no
  longer cached at all.
- The resolution cache key now includes a short digest of the request's
  scheme, host and path, so the canonical URL and `og:url` built from one host
  are no longer served to another host sharing the site ID. New key shape:
  `<prefix>:<site_id>:<language>:<app.model>:<pk>:v<gen>:p<paths gen>[:<view>][:<request digest>]`.
  Existing cached entries simply stop matching after the upgrade.
- `Provider.cacheable = False` now works: while such a provider is registered,
  the resolver neither reads nor writes the resolution cache
  (`BaseResolver.is_cacheable`).
- `robots.txt` now appends the `ROBOTS_SITEMAP_URLS` lines to the
  `ROBOTS_TXT_FALLBACK` body too, so a fresh install without any saved version
  still announces its sitemaps.
- `robots.txt` `Sitemap:` lines are built for every request and are no longer
  part of the cached body. Before, with `ROBOTS_CACHE_TTL > 0`, every host
  sharing a site ID got the host of the first request. Relative entries are now
  made absolute like canonical URLs, so they follow `CANONICAL_DOMAIN` and
  `FORCE_HTTPS_CANONICAL` (which defaults to `True`: a relative entry served
  over plain HTTP now gets an `https://` URL). New body cache key:
  `<prefix>:robots:body:<site_id>:v<gen>`; 0.3.0 entries stop matching.
  `RobotsTxt.render_body()` returns the body without the `Sitemap:` lines;
  `RobotsTxt.render(request)` is unchanged.
- Publishing `robots.txt` versions is safe under concurrency. Adding a version
  in the admin saves and publishes in one transaction; `RobotsTxt.activate()`
  and new versions lock the scope's rows first, so two concurrent adds no
  longer read the same highest version number (see below for a scope's first
  version). An activation
  that loses a race shows an admin error ("Another version was published at
  the same time. Reload and try again.") instead of a server error; a version
  added in that case is kept, unpublished, in the history.
- `RobotsTxt.save(update_fields=["site_id"])` on an active row now updates its
  `active_marker` too.
- `robots.txt` version numbers are unique per scope, enforced by the database:
  constraint `seo_suite_robots_unique_site_version` on `(site_id, version)` and
  the conditional `seo_suite_robots_unique_global_version` on `version` for
  all-sites rows (`site_id` empty). The row lock could not cover the first
  version of a scope, so two concurrent first versions could both become
  version 1. Now an add whose number was taken meanwhile is retried with the
  next number (up to `RobotsTxt.VERSION_ATTEMPTS`, 5, each in a savepoint), and
  every add runs in a transaction that locks the scope, also outside an
  enclosing transaction.
- The admin index of a contrib app (`/admin/seo_suite_seopath/`,
  `/admin/seo_suite_seoobject/`) no longer answers 404 for a user who has
  permissions on that app's models but none on core models.
- `seopath` and `seoobject` no longer accept two "all sites" rules (no site
  set) for the same path and language, or the same object and language. The
  existing unique constraints include the nullable `site_id`, and NULLs never
  collide, so duplicates could be saved and the provider picked one of them
  arbitrarily. New conditional constraints `seopath_unique_path_lang_all_sites`
  and `seoobject_unique_object_lang_all_sites` cover the rows without a site.
  The admin form reports the duplicate on every database. PostgreSQL and SQLite
  also enforce it in the database; MySQL and MariaDB have no partial indexes,
  so Django reports check warning `models.W036` there and only the form-level
  validation (`full_clean()`) applies.
- `seopath` rules match under a sub-path deployment. With a script prefix
  (`SCRIPT_NAME="/app"`) a rule stored as the app-relative path (`/about/`)
  now matches as well as one stored as the full path (`/app/about/`); when both
  exist with the same site and language, the full-path rule wins.
- `seoobject` no longer logs an exception on every request for an allowlisted
  model with a UUID or string primary key. `SeoObject.object_id` stays an
  integer column, so such objects simply get no rule (no query is made).
- With `CACHE_TTL > 0`, the `seopath` lookup is cached, "no rule" included, so
  a page no longer costs a `SeoPath` query on every request. Saving or deleting
  a `SeoPath` row expires every cached lookup through the paths generation
  counter. With `CACHE_TTL = 0` behaviour and query counts are unchanged.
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
- **Behaviour change:** a page's `og_image` now overrides a site-wide default
  `og.image`. Previously `DEFAULTS = {"og": {"image": "/default.png"}}` beat an
  object's or view's `og_image` for `og:image`, while `twitter:image` used the
  page image, so the two tags disagreed. A layer that sets `og_image` now writes
  it into both `og["image"]` and `twitter["image"]`, overriding every lower
  layer; an `og`/`twitter` dict in the same layer that sets its own `image` key
  still wins for that dict.
- An explicit empty `og_image` (`None` or `""`, e.g. `seo_og_image = ""` on a
  view) now removes the image completely, including one that came from a lower
  layer's `og["image"]`; no image tags are rendered and `twitter:card` falls
  back to `summary`.
- `og=None` / `twitter=None` now clear the lower layers' dict, and
  `jsonld=None` / `extra_head=None` now drop the lower layers' entries, as the
  three-state rule promises. `{}` and `[]` still change nothing, and a higher
  layer can set values again after a clear.
- `og` and `twitter` keys whose value is `None` or `""` are dropped from the
  finalized metadata instead of being kept as empty entries.
- The `WebSite` and `Organization` JSON-LD `url`, the `BreadcrumbList` item
  URLs, the `Article`/`Person`/`WebPage` URLs and the hreflang alternates from
  `build_hreflang_alternates` now follow `CANONICAL_DOMAIN` and
  `FORCE_HTTPS_CANONICAL` like the canonical. They used
  `request.build_absolute_uri`, so behind a TLS-terminating proxy they were
  `http://` next to an `https://` canonical, and they ignored
  `CANONICAL_DOMAIN`. `WebSite`/`Organization` now also emit `url` without a
  request when `CANONICAL_DOMAIN` is set.
- `Article` and `Product` JSON-LD images are absolute URLs. A value returned by
  an object's `get_schema_image` hook is still used verbatim.
- A protocol-relative URL (`//cdn.example.com/a.png`) is treated as absolute:
  it keeps its host (and gets `https:` when `FORCE_HTTPS_CANONICAL` is on)
  instead of being appended to the site's host.
- `SeoSitemap` now computes `<loc>` through the resolver, so `SeoPath` and
  `SeoObject` canonical overrides reach the sitemap. The resolution skips the
  cache, the `seo_metadata_resolved` signal and JSON-LD building, so a schema
  profile that reads a related object no longer costs one query per item. A
  canonical on another domain than the sitemap's falls back to the item's
  default location instead of being moved onto the sitemap's domain.
  Items are resolved for the site Django's sitemap view passes in, so on a
  multi-site project each site's sitemap follows that site's rules; override
  `SeoSitemap.get_seo_site_id(site)` when `SITE_ID_RESOLVER` numbers sites
  differently from `django.contrib.sites`.

### Security
- The `robots.txt` admin action "Roll back to the selected version" now
  requires the `change_robotstxt` permission. Before, any staff user who could
  open the changelist, including one with only the view permission, could put
  an old version live.

### Upgrade notes
- Run `migrate` after upgrading. 0.4.0 adds migration `0002_unique_all_sites_rules`
  to `seo_suite_seopath` and `seo_suite_seoobject`. If the database already holds
  duplicate all-sites rules, the migration stops before changing anything and
  lists them (path and language, or content type, object id and language).
  Delete the surplus rows in the admin and run `migrate` again; nothing is
  deleted automatically.
- Core gains migration `seo_suite.0002_unique_robots_versions`, which adds the
  `robots.txt` version constraints. If a scope already holds the same version
  number twice, it stops before changing anything and lists the scope, the
  number and the row ids. Give the surplus rows free numbers (for example
  `RobotsTxt.objects.filter(pk=...).update(version=...)` in `manage.py shell`)
  or delete surplus inactive versions, then run `migrate` again.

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
