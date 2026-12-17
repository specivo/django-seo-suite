# Changelog

All notable changes to this project are documented in this file. The format is
based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project
follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.5.0] - 2026-12-16

Technical SEO in one release: redirects and a 404 log, indexing control,
sitemap indexes with images, video and news, IndexNow, metadata for headless
frontends, and `seo_check`, a command that checks a site's SEO output.
Everything new is off until you configure it: installing or upgrading changes
no existing response, apart from the points listed under "Upgrade notes".

### Upgrade notes

Read these before upgrading from 0.4.0.

- **Breaking: Django 5.2 or later and Python 3.11 or later are required.**
  Django 4.2 and Python 3.10 are no longer supported. Each release supports the
  newest Django release; a Django version is dropped when the Django project
  ends its support.
- **Breaking: the view decorator `robots_tag` is now `x_robots_tag`** (in
  `seo_suite.decorators` and `seo_suite.extension`). There is no alias: update
  imports and `@robots_tag(...)` uses.
- **Breaking: cache invalidation is connected only to SEO models.** The
  `post_save`/`post_delete` receivers are now connected only to models that use
  `SeoModelMixin` and to models listed in `OBJECT_MODELS`, no longer to every
  model, so other models get Django's fast delete back. If a cached page
  depends on another model (for example a provider that reads a related model),
  send the signal from that model's `post_save`/`post_delete` yourself:

  ```python
  from seo_suite.extension import seo_cache_invalidate

  seo_cache_invalidate.send(sender=None, instance=affected_object)
  # or: seo_cache_invalidate.send(sender=None, identity="app_label.model_name:pk")
  ```

  Code that disconnected the receivers with
  `post_save.disconnect(dispatch_uid="seo_suite_invalidate_post_save")` and no
  sender no longer matches: they are connected per sender now.
- **Run `migrate`.** Stop the processes that write the SEO tables while it runs.
  - **New core table `Preference`** (`seo_suite.0005_preference`), behind the
    new admin page "SEO Suite preferences". With no row saved, every value
    comes from `SEO_SUITE` as before.
  - **`site_scope` columns** on `RobotsTxt`, `SeoPath` and `SeoObject`
    (`seo_suite` `0003_robots_site_scope` and
    `0004_robots_site_scope_constraints`; `seo_suite_seopath` and
    `seo_suite_seoobject` `0003_site_scope` and `0004_site_scope_constraints`),
    so MySQL and MariaDB enforce the all-sites uniqueness rules too. `0003` adds
    and fills the column in batches and always succeeds. `0004` first checks the
    data: if there are duplicate all-sites rows (possible on MySQL and MariaDB,
    where the 0.4.0 constraints were never created) or rows with site ID 0, it
    stops, lists them with their ids, and changes nothing. The site keeps
    working meanwhile. Fix the rows and run `migrate` again:
    - robots.txt: `RobotsTxt.objects.filter(pk=<id>).update(version=<unused number>)`,
      `update(site_id=None)` for a row with site ID 0, or delete surplus
      inactive versions;
    - path and object rules: delete the surplus rows in the admin, and give
      rows with site ID 0 a real site or none.

    Site ID 0 is no longer accepted. Code that writes these tables with raw SQL
    must set `site_scope` too. The check constraint is enforced from MySQL
    8.0.16; older 8.0 servers ignore it and Django reports `models.W027`.
    Upgrading straight from 0.3.0: run `migrate` with 0.4.x installed first.
  - **`pin_digest` columns** (`seo_suite_seopath` and `seo_suite_seoobject`
    `0005_pin_digest`), used by `seo_pin`.
  - The new optional apps bring their own migrations when you install them:
    `seo_suite.contrib.redirects` (`0001_initial`, `0002_not_found_path`,
    `0003_redirect_import`) and `seo_suite.contrib.indexnow` (`0001_initial`).
- **Run `collectstatic`.** The robots.txt admin form uses a new stylesheet
  (`seo_suite/admin/ai_crawlers.css`). Package data now includes
  `seo_suite/data/*.json` and `seo_suite/static/**/*.css`.
- **Hidden sitemaps are removed from robots.txt.** With `SITEMAP_HIDDEN` set,
  the served robots.txt drops every line that names a hidden sitemap path,
  whatever its key (`Sitemap`, `Allow`/`Disallow`, comments), including
  versions saved before the setting, rollbacks, `ROBOTS_TXT_FALLBACK`,
  `ROBOTS_SITEMAP_URLS` and cached copies. Sites without `SITEMAP_HIDDEN` get a
  byte-identical robots.txt. Code that calls `get_sitemaps()` to list every
  section must pass `include_hidden=True` once sections are hidden.
- **IndexNow pauses 1 second between requests by default.** `seo_indexnow
  submit` and `send` now wait `INDEXNOW["REQUEST_PAUSE"]` (1.0 s) between two
  requests of a run. Set it to `0` for the old behaviour. A pause that would
  pass `--max-seconds` stops the run with exit code 2 instead.
- **Sitemap paging: a URL can move to a later page.** `SeoSitemap` now cuts a
  section into pages before it drops excluded items (noindex, `include_item()`,
  `SITEMAP_EXCLUDE`, cross-host canonicals when enabled); 0.4.0 resolved every
  item of the section on every page request. Only sections larger than one page
  (`limit`, 50,000 by default) that have excluded items are affected: a URL can
  move to a later `?p=`, a page can list fewer URLs (or none), and the index can
  list one more page. The set of URLs, their order and robots.txt are
  unchanged, and no URL is removed. With i18n, a page holds
  `limit // number of languages` items. To avoid it, keep sections under
  `limit`.
- **`seo_check` checks JSON-LD by default.** The 15 new `jsonld.*` rules are on,
  so a deploy gate that runs `seo_check --fail-on error` can start failing on
  pages with broken structured data (a relative image URL, a `Product` without
  `name`). While you fix the data, turn them off with
  `SEO_SUITE["CHECKS"]["RULES"] = {"jsonld": "off"}` (or per rule, for example
  `{"jsonld.required": "off"}`), or raise `--fail-on`. The `SeoPath` and
  `SeoObject` admins also refuse to save structurally broken `extra_jsonld` in
  new or changed items (invalid JSON, no `@type`, a relative URL, too deep).
- **The admin refuses malformed robots directives.** A `SeoPath`/`SeoObject` row
  saved earlier with an unknown or malformed robots token (for example
  `googlebot: noindex`) must be corrected before it can be saved again; the
  robots guide has a shell snippet that lists such rows. A settings `robots`
  value with `noarchive`, `nocache` or an unknown directive now raises
  `seo_suite.W033`; silence it if another crawler needs the directive.
- **Custom resolvers.** A `RESOLVER_CLASS` that overrides `resolve()` itself
  must call `seo_suite.guard.apply_indexing_guard(finalized, context)` after its
  cache step and again after `dispatch_resolved()`, or the indexing guard does
  not reach its pages; it should also call `finalized.normalise_robots()` after
  `dispatch_resolved()`, as `BaseResolver.resolve()` does.
- **Overridden templates.** A project that overrides `seo_suite/head.html` must
  add `{% seo_verification %}` (or `{% include "seo_suite/_verification.html" %}`)
  to get verification tags. A project that overrides `seo_suite/sitemap.xml`
  needs the image, video and news loops of the package template to output them.
- **Image and video URLs.** Signed, expiring URLs are never published in
  sitemaps; with `DEBUG = True` they raise `UnstableImageURL` /
  `UnstableVideoURL`. Detection now also covers video-platform tokens (Kaltura
  `ks`, `jwt`, `access_token`, a JSON Web Token in `token`/`auth`/`bcov_auth`,
  `sig`/`signature` with an expiry). International host names are written in
  their `xn--` form. File-field images need a `MEDIA_URL` that starts with `/`
  or is absolute.
- **New system checks** can report configuration that was silent before. None
  of them is an error on a plain install. The full list is on the installation
  page.
- **Cache keys.** Resolutions are cached under the concrete model's lower-case
  label, so entries cached for proxy models (or app labels with capitals) under
  the old key are no longer read and expire by `CACHE_TTL`. Listing a proxy in
  `OBJECT_MODELS` now covers its concrete model and the other proxies too.
- **Internal helpers removed:** `seo_suite.cache.get_robots` and `set_robots`
  (never in `seo_suite.extension`) are replaced by `robots_body(site_id, compute)`.
- **Middleware order.** To use the new middlewares, see "Middleware order" on
  the installation page: `UpdateCacheMiddleware` first, then
  `RobotsTagMiddleware`, `SecurityMiddleware`, WhiteNoise, `RedirectMiddleware`,
  and `LocaleMiddleware`/`CommonMiddleware` below it. After changing an
  `X-Robots-Tag` rule behind a CDN or the cache middleware, purge the cached
  copies: they keep the header they were cached with.

### Security

- Redirect rules: regex rules are opt-in, need their own permission and pass a
  strict backtracking check; an import refuses external hosts unless allowed,
  dot segments and loops. Uploaded import files can go to a private storage
  (`REDIRECTS_IMPORT_STORAGE`).
- The 404 log never stores IP addresses, user agents, referrers or query
  strings, and its writes are bounded per process.
- Exported and error CSV files neutralise spreadsheet formulas in every cell.
- Sitemaps never publish signed, expiring storage or CDN URLs.
- `seo_check --links --external` refuses private, loopback, link-local and
  reserved addresses, allows only http/https on ports 80 and 443, re-checks
  every redirect and honours robots.txt. IndexNow posts only to a fixed set of
  endpoints, follows no redirect and never logs the key.
- `X-Robots-Tag` values are parsed and must be printable ASCII, so a value can
  never add a second header.

### Added

- **Django 6.1** support (tested with Python 3.12 to 3.15), and **Python 3.15**
  with Django 6.1.
- **Redirect manager**, the optional app `seo_suite.contrib.redirects`:
  - `RedirectMiddleware` answers 404 responses with 301, 302, 307, 308, 410 or
    451 from rules kept in the admin. Rules can apply to one site or language
    (a rule for `en` also answers `en-us`); regex rules are opt-in
    (`REDIRECTS_REGEX`); approximate hit counts (`REDIRECTS_TRACK_HITS`);
    loops and chains are refused on save. A response can opt out with
    `seo_suite_no_redirect = True`.
  - `manage.py seo_redirects check|flatten`; public `match()`,
    `bulk_changes()` and `invalidate_redirects()`.
  - **Automatic redirects** when an object's URL changes: `AutoRedirectMixin`
    (`seo_redirect_fields`, optional `seo_is_live()` and
    `seo_redirect_site_id()`) or `register_auto_redirects()` for third-party
    models. A 301 from the old path is written after commit, chains collapse,
    moving back never leaves a loop, and hand-written rules are kept.
    `record_url_change()` and `auto_redirects_disabled()` cover bulk updates.
  - **404 log** (`NOT_FOUND_LOG`, off by default): one row per site and path
    with hits, first and last seen, counted only for GET/HEAD 404s no rule
    handled. Scanner probes are skipped (`NOT_FOUND_LOG_IGNORE`,
    `DEFAULT_NOT_FOUND_IGNORE`); writes are throttled and capped
    (`NOT_FOUND_LOG_MAX_ROWS`, 50,000). At the cap, paths with one hit unseen
    for 7 days are evicted first; new paths are dropped only while it is still
    full. Retention `NOT_FOUND_LOG_RETENTION_DAYS` (90), purged by
    `seo_purge notfound`, the admin actions, or in-request pruning
    (`NOT_FOUND_LOG_PRUNE_IN_REQUEST`) on hosts without cron. In the admin,
    rows become redirects or are marked ignored.
  - **Import and export** of redirect rules as CSV or JSON Lines:
    `seo_export redirects` and `seo_import redirects FILE` (`--dry-run`,
    `--mode merge|replace`, `--overwrite`, `--allow-external-hosts`,
    `--site-map`, `--max-seconds`, `--restart`, `--start-row`, `--errors`).
    A broken file imports nothing; a stopped run continues where it stopped.
    Admin Import (in 10-second slices) and Export buttons.
  - System checks `E020`–`E023`, `W020`–`W023`.
- **Non-production indexing guard** (`INDEXING_GUARD`, `INDEXING_GUARD_HOSTS`,
  `INDEXING_GUARD_ROBOTS_TXT`): every page's robots meta becomes
  `noindex, nofollow`, `RobotsTagMiddleware` sends `X-Robots-Tag: noindex,
  nofollow` on every response, `/robots.txt` serves `Disallow: /`, sitemaps
  list no URLs and the admin shows a warning. `indexing_blocked()` and
  `apply_indexing_guard()` in `seo_suite.extension`. Checks `E030`,
  `W030`–`W032`.
- **`X-Robots-Tag` headers** from `RobotsTagMiddleware`: path rules
  (`ROBOTS_HEADER_RULES`, optionally by content type), the page's own robots
  value (`ROBOTS_HEADER_FROM_METADATA`), and the `x_robots_tag(value)`
  decorator and `set_robots_header(response, value)`, which work without the
  middleware. An application's own header is never replaced. Checks `E032`,
  `W034`–`W036`.
- **Structured robots directives**: `RobotsDirectives` (`parse()`,
  `from_value()`, `serialise()`, `validate()`, `|` for the restrictive
  combine) and `is_noindex()` in `seo_suite.robots` and `seo_suite.extension`.
  `robots` accepts a string, a dict or a `RobotsDirectives`.
  `FinalizedSeoMetadata.robots_directives` and `.normalise_robots()`.
  `RobotsDirectivesField`, a structured robots editor used by the `SeoPath` and
  `SeoObject` admins. Setting `ROBOTS_NORMALISE` writes stored strings
  normalised (off by default: strings render as stored). Checks `E031`, `W033`.
- **AI crawler presets** in the robots.txt admin: 11 crawlers from OpenAI,
  Anthropic, Google, Apple, Perplexity and Common Crawl in three groups
  (training, AI search, user fetches), written into a managed block; presets
  only block and an upgrade never ticks one. `seo_robots_presets
  --list|--check|--refresh`. `seo_suite.robots_match`, an RFC 9309 robots.txt
  parser and matcher. Checks `E033`, `I030`.
- **Site-verification meta tags** (`VERIFICATION`, per site): Google Search
  Console, Bing Webmaster Tools, Yandex Webmaster and any other service under
  `other`, rendered in `{% seo_head %}` and the new `{% seo_verification %}`
  tag. Tokens up to 256 characters. `verification_tags()` in
  `seo_suite.extension`. Check `E034`.
- **Sitemap indexes** served by `seo_suite.sitemaps.urls` (sections discovered
  or listed in `SITEMAPS`), the `seo_sitemap build` command (atomic static
  files, gzip), explicit exclusions (noindex pages, `SITEMAP_EXCLUDE`),
  `SITEMAP_CACHE_TTL`, `SITEMAP_PAGE_SIZE`, keyset paging, and opt-in
  `SeoSitemap` attributes `exclude_cross_host_canonical`, `lastmod_cleanup`
  and `location_cleanup`. `Provider.prefetch()` and `Context.prefetched()` for
  batched provider queries. Checks `E040`–`E042`, `E048`, `W040`.
- **Image, video and news sitemaps**: `image_fields` / `images(item)`
  (`SitemapImage`), `videos(item)` (`SitemapVideo`), and the `NewsSitemap`
  section type (`SitemapNews`, `google_news_language()`; title source
  `NEWS_TITLE_SOURCE`, `NEWS_TITLE_FIELD`, `NewsSitemap.news_title_fields`).
  Checks `W041`, `W042`, `W045`.
- **Hidden sitemaps** (`SITEMAP_HIDDEN`): chosen sections served only at a
  secret folder or file names, with their own index, for search consoles;
  optional `verify_crawlers` (reverse and forward DNS of Googlebot and
  Bingbot). `seo_sitemap secret`, `seo_sitemap build --hidden`. This is
  obscurity, not access control. Checks `E046`, `E047`, `W037`, `W038`,
  `W046`–`W049`.
- **`seo_sitemap explain URL`** says why a URL is in or out of the sitemap, and
  **`seo_sitemap coverage`** counts every section's URLs by status. Admin page
  "Explain a sitemap URL".
- **IndexNow** (`INDEXNOW`, off until a key is set): the key file at
  `/<KEY>.txt`, `seo_indexnow genkey|submit|send|status`, and the optional queue
  app `seo_suite.contrib.indexnow` that queues saves and deletes of public
  sitemap items after commit for `send` from cron. Only public sitemap URLs on
  your own host are sent. `BATCH_SIZE` (10,000), `REQUEST_PAUSE` (1.0 s),
  `MAX_REQUESTS_PER_RUN`; retries with backoff on 429, 5xx and timeouts.
  Checks `E043`, `E044`, `W043`, `W044`.
- **Headless frontends**: `seo_suite.headless.to_data()` (JSON-safe resolved
  metadata, schema version 1), `resolve_data()`, the opt-in `SeoMetadataView`
  JSON endpoint and the view hook `get_seo_headless_object()`. Setting
  `HEADLESS_FIELDS`, check `E045`.
- **`seo_check`** finds technical SEO mistakes in rendered pages (status codes,
  titles and descriptions, canonicals, robots, hreflang, sitemap coverage, the
  Site domain, the indexing guard), in-process, from resolved metadata
  (`--mode resolve`) or over HTTP (`--base-url`); sampling, resumable runs,
  JSON Lines/CSV output and `--fail-on` for deploy gates. Settings in `CHECKS`.
  Extensions add rules through `Rule`, `Finding`, `Page` and `rule_registry`.
  Checks `E050`, `W050`.
  - **Local JSON-LD validation**: `seo_suite.schema.validate_jsonld()`, 15
    `jsonld.*` rules, `seo_suite.testing.assert_valid_jsonld()`, save-time
    checks of `extra_jsonld`, and `jsonld_required`/`jsonld_recommended`/
    `jsonld_url_fields`/`jsonld_date_fields` on `SchemaProfile`.
  - **Link checker** (`--links`, opt-in): broken and redirected links, images
    and `srcset` candidates, each target checked once; `--external` through an
    SSRF guard. Thirteen `links.*` rules; `CHECKS` keys `EXTERNAL_HOSTS` and
    `USER_AGENT`.
- **Adoption tools**: `seo_snapshot` records what every URL emits,
  `seo_compare` diffs two snapshots or crawl exports by URL pattern and can gate
  a deploy, and `seo_pin` writes the old values of changed URLs as path or
  object rules. `seo_suite.htmlpage` is public.
- **Admin preferences**: the "SEO Suite preferences" page changes selected
  settings without a deploy (IndexNow pacing, the news title source); a saved
  value wins over `SEO_SUITE` unless the key is in `LOCKED_PREFERENCES`.
  Changes are logged and sent as `preference_changed`. Extensions register
  their own with `seo_suite.preferences.register()`. Checks `E018`, `E019`,
  `W018`, `W019`.
- **Batched purging**: `seo_purge` (`--older-than`, `--retention`, `--all`,
  `--over-cap`, `--list`, `--dry-run`, `--batch-size`, `--sleep`,
  `--max-seconds`; exit code 2 when work is left), `delete_in_batches()`,
  `PurgeResult`, the purge target registry (`PurgeTarget` with `evictable=`,
  `after_purge=`, `over_cap()`, `is_full()`), `PurgeActionsMixin`, and settings
  `PURGE_BATCH_SIZE`, `PURGE_SLEEP`, `PURGE_ADMIN_MAX_SECONDS`. Checks `E010`,
  `E011`, `W010`, `W011`.
- `seo_suite.htmlpage.JsonLdBlock` gains `text` and `error`.

### Changed

- The package's PyPI "Homepage" link points to
  <https://specivo.io/django-seo-suite/>; the GitHub repository is listed as
  "Repository".
- A redirect rule saved in the admin is no longer marked as created
  automatically, so automatic redirects never change or delete it.
- `get_sitemaps()` and `get_sitemap_classes()` leave hidden sections out unless
  `include_hidden=True`; `bounds_key()` takes an optional `variant`. A static
  sitemap build directory holds a `.seo_suite_sitemaps` marker file.
- The robots.txt add form refuses content that names a hidden sitemap path,
  also when encoded twice, in another letter case or in a query.
- `W006` and `E003` also cover `SITEMAP_CACHE_TTL`.
- The test suite runs on file-based SQLite (DELETE and WAL), PostgreSQL, MySQL
  and MariaDB (`scripts/test-databases.sh`), and CI has a MySQL 8.4 job.
  Local performance tests live in `tests/perf/`.

### Fixed

- On MySQL and MariaDB the database now enforces the all-sites uniqueness of
  robots.txt version numbers, `SeoPath` rules and `SeoObject` rules (see the
  `site_scope` migrations above).
- Cached metadata is invalidated across proxy models and multi-table
  inheritance, and `OBJECT_MODELS` is matched by concrete model. A cache error
  while invalidating after commit is logged instead of raised after a
  successful save.
- Pages keep working when the cache backend is down: a cache error while a
  page renders is logged (at most once a minute per process) and the request is
  served uncached; `/robots.txt` is read from the database. A robots.txt
  version activated during a request can no longer leave the old body cached.
- A bad `OBJECT_MODELS` value no longer raises `TypeError` on saves; check
  `E004` still reports it.
- Saving or deleting any model in a project no longer disables Django's fast
  delete (see the upgrade note on cache invalidation).

## [0.4.0] - 2026-12-15

A correctness and hardening release: caching, multi-host and multi-site
setups, robots.txt publishing, merge rules and the extension contract.

### Upgrading from 0.3.0

- **Run `migrate`.** Three apps get a new migration:
  `seo_suite.0002_unique_robots_versions`,
  `seo_suite_seopath.0002_unique_all_sites_rules` and
  `seo_suite_seoobject.0002_unique_all_sites_rules`. Each one stops before
  changing anything if the data breaks the new rule, and lists the rows:
  - duplicate all-sites `SeoPath` or `SeoObject` rules (path and language, or
    content type, object id and language): delete the surplus rows in the
    admin;
  - the same `robots.txt` version number twice in one scope (scope, number and
    row ids): give the surplus rows free numbers, for example
    `RobotsTxt.objects.filter(pk=...).update(version=...)` in
    `manage.py shell`, or delete surplus inactive versions.

  Then run `migrate` again. Nothing is deleted automatically.
- **Page images and explicit empties.** A page's `og_image` now overrides a
  site-wide default `og.image`. `og_image=""` (or `None`) removes the image,
  `og=None` and `twitter=None` clear the lower layers' dict, and `jsonld=None`
  and `extra_head=None` drop the lower layers' entries.
- **Absolute URLs.** `og:image`, `twitter:image`, `og:url`, JSON-LD URLs and
  images, hreflang alternates and relative robots.txt `Sitemap:` lines are now
  absolute and follow `CANONICAL_DOMAIN` and `FORCE_HTTPS_CANONICAL`. That
  setting defaults to `True`, so a relative URL served over plain HTTP now gets
  `https://`.
- **Sitemaps.** `SeoSitemap` uses the full resolved canonical (including
  `SeoPath` and `SeoObject` overrides), resolves items for the site the sitemap
  view passes in, and leaves out `noindex` items. Set `exclude_noindex = False`
  to keep them; override `get_seo_site_id(site)` if `SITE_ID_RESOLVER` numbers
  sites differently from `django.contrib.sites`.
- **`DEFAULT_SCHEMA_PROFILES` now takes effect.** Projects that set it get new
  JSON-LD blocks on every page.
- **robots.txt rollback** needs the `change_robotstxt` permission.
- **Extension API.** `FinalizedSeoMetadata` is mutable. `seo_metadata_resolved`
  and `seo_head_rendering` no longer propagate receiver exceptions; they are
  logged. `seo_suite.providers.ProviderResult` is removed.
- **Cache.** The resolution and robots.txt cache keys changed, so existing
  entries are simply unused after the upgrade. Only objects that can be
  invalidated are cached now (`SeoModelMixin` instances and `OBJECT_MODELS`).
- **System checks.** `manage.py check` may now report misconfiguration that was
  silent before (`seo_suite.E001`–`E006`, `W001`–`W006`).
- **Python 3.14** is supported.

### Security

- The `robots.txt` admin action "Roll back to the selected version" requires
  the `change_robotstxt` permission. Before, any staff user who could open the
  changelist, including one with only the view permission, could put an old
  version live.

### Added

- Python 3.14 support (with Django 5.2.8+ and Django 6.0).
- `seo_suite.extension` is the complete public import surface, with an
  `__all__`. New re-exports: `FinalizedSeoMetadata`, `BaseResolver`,
  `Resolver`, `get_resolver`, `SchemaProfile`, `schema_registry`,
  `build_profiles`; the cache helpers `connect_object_rule_invalidation`,
  `connect_path_rule_invalidation`, `invalidate`, `invalidate_instance`,
  `invalidate_paths` and `paths_generation`; and, loaded lazily on first
  access, the model bases `SeoColumnsMixin`, `AbstractSeoColumns`,
  `AbstractSeoPath` and `AbstractSeoObject`.
- `AbstractSeoPath` and `AbstractSeoObject` moved to
  `seo_suite/contrib/seopath/abstract.py` and
  `seo_suite/contrib/seoobject/abstract.py`, so they can be subclassed without
  installing the contrib apps. The old `…models` import paths still work.
- Resolver layer hooks: `Resolver.collect_layers` calls `get_global_layer`,
  `get_site_layer`, `get_provider_layers`, `get_object_layer` and
  `get_view_layer`. Override one in a `RESOLVER_CLASS` subclass to change a
  single layer.
- System checks, run by `manage.py check` (filter with `--tag seo_suite`):
  errors `seo_suite.E001`–`E006` (unusable `RESOLVER_CLASS`,
  `JSONLD_SERIALIZER` or `SITE_ID_RESOLVER`; unknown `CACHE_BACKEND` alias
  while caching is on; `OBJECT_MODELS` entries that are not installed models;
  `contrib.seoobject` without `django.contrib.contenttypes`; `DEFAULTS` /
  `SITE_DEFAULTS` keys that are not `SeoMetadata` fields) and warnings
  `seo_suite.W001`–`W006` (no `seo_suite.context.seo` context processor;
  `OBJECT_MODELS` without `contrib.seoobject`; non-integer primary keys in
  `OBJECT_MODELS`; unknown `SEO_SUITE` keys; unregistered
  `DEFAULT_SCHEMA_PROFILES` keys; caching on a `DummyCache`).
- User-facing strings are marked for translation: model and field names and
  help texts, app names, the admin section name, the robots.txt admin texts and
  messages, the `seopath` admin fieldset titles, and the `SeoListViewMixin`
  page suffix ("%(title)s – Page %(page)s"). No catalogs ship yet; English
  output and migrations are unchanged. The wheel includes
  `seo_suite/locale/*/LC_MESSAGES/*` once catalogs exist.
- `SeoSitemap.get_seo_site_id(site)`: the site id a sitemap's items are
  resolved for (see Fixed).
- `seo_suite.canonical.absolutize(url, context)`: makes a URL absolute with the
  canonical rules; leaves empty, non-string and `data:` values unchanged.
- `Context.extra["skip_schema"]`: when true, `SeoModelMixin` and `SeoViewMixin`
  build no JSON-LD.

### Changed

- **Behaviour change:** a page's `og_image` overrides a site-wide default
  `og.image`. Before, `DEFAULTS = {"og": {"image": "/default.png"}}` beat an
  object's or view's `og_image` for `og:image`, while `twitter:image` used the
  page image, so the two tags disagreed. A layer that sets `og_image` now
  writes it into both `og["image"]` and `twitter["image"]`; an `og`/`twitter`
  dict in the same layer that sets its own `image` key still wins for that
  dict.
- **Behaviour change:** `og:image`, `twitter:image` and `og:url` are absolute
  URLs (`/media/a.png` becomes `https://<host>/media/a.png`), built with
  `CANONICAL_DOMAIN`, else the request host. Absolute values keep their host.
  Without a request and without `CANONICAL_DOMAIN` they stay relative.
- **Behaviour change:** `SeoSitemap` leaves out items whose resolved `robots`
  contains `noindex` (or `none`). Set `exclude_noindex = False` on the sitemap
  class to keep them.
- `FinalizedSeoMetadata` is no longer frozen, so `seo_metadata_resolved`
  receivers can set fields such as `metadata.title`. The change never reaches
  the resolution cache. `SeoMetadata` stays frozen.
- `seo_metadata_resolved` and `seo_head_rendering` are sent with
  `send_robust`: a raising receiver is logged on the `seo_suite` logger at
  ERROR and the page still renders. A raising head renderer is logged too (it
  was skipped silently).
- With `CACHE_TTL > 0` the `seopath` lookup is cached, "no rule" included, so a
  page no longer costs a `SeoPath` query on every request. With
  `CACHE_TTL = 0` behaviour and query counts are unchanged.
- The row-selection score shared by both contrib providers is
  `seo_suite.contrib.base.rule_specificity(row, site_id, lang)`. The private
  `PathProvider._specificity`, `ObjectProvider._specificity` and
  `ObjectProvider._is_allowlisted` are gone (`seo_suite.cache.is_allowlisted`
  replaces the last).
- Documentation: meta keywords is described as a legacy field that Google
  ignores; Google stopped showing FAQ rich results on 7 May 2026, while
  `FAQPage` stays available as plain Schema.org output; the `noarchive`
  directive has no effect in Google.
- The license copyright line reads "Specivo and django-seo-suite
  contributors". The MIT text is unchanged.
- CI runs the suite against PostgreSQL 17, checks that migrations are up to
  date, and fails on deprecation warnings on the newest Python/Django pair. The
  tox flag environments (`sites`, `nocontrib`, `pro`) cover every Django line.
  Set `SEO_SUITE_TEST_DATABASE_URL=postgres://...` to run the tests against
  PostgreSQL locally.
- Every GitHub Action in the CI and publish workflows is pinned by full commit
  SHA, with the version in a comment, and the publish workflow uses the current
  releases. `scripts/check-action-pins.sh` fails CI on any unpinned `uses:`.
- Lint enforces complexity limits: ruff `C901` (mccabe, 15) and `PLR09` (at
  most 6 returns, 12 branches, 5 arguments, 50 statements per function), tests
  exempt; `scripts/` is linted too. A CI job lists functions above cognitive
  complexity 15 (complexipy) in the job summary without failing the build; on
  pull requests it adds the report of `scripts/complexity_diff.py`, which shows
  what the change made worse.
- The build backend floor is `setuptools>=62.3`, needed for the recursive
  package-data glob.

### Fixed

- Cache generation counters (per object and for `robots.txt`) no longer expire
  with the cache backend's default timeout. They are stored without a timeout
  and seeded with the current time, so a counter recreated after eviction never
  matches an old entry. Before, an edit made after the counter expired could
  keep serving the old metadata or `robots.txt` body for a full TTL.
- Cache invalidation runs when the surrounding transaction commits
  (`transaction.on_commit`), for model saves and deletes,
  `seo_cache_invalidate` and `RobotsTxt.activate()`. A concurrent request can
  no longer cache pre-commit data under the new generation, and a rolled-back
  save invalidates nothing.
- Saving or deleting a `SeoObject` row invalidates the cached resolution of its
  target; saving or deleting a `SeoPath` row invalidates all cached
  resolutions (a global paths counter is part of every key). Projects with
  their own concrete `AbstractSeoObject` / `AbstractSeoPath` subclass wire it
  with `connect_object_rule_invalidation(model)` /
  `connect_path_rule_invalidation(model)`.
- Only objects that can be invalidated are cached: `SeoModelMixin` instances
  and models listed in `OBJECT_MODELS`. Saving or deleting an allowlisted
  model's instance invalidates its cached resolution; other objects are no
  longer cached.
- The resolution cache key includes a short digest of the request's scheme,
  host and path, so a canonical and `og:url` built for one host are no longer
  served to another host sharing the site ID. New key shape:
  `<prefix>:<site_id>:<language>:<app.model>:<pk>:v<gen>:p<paths gen>[:<view>][:<request digest>]`.
- `Provider.cacheable = False` works: while such a provider is registered, the
  resolver neither reads nor writes the resolution cache
  (`BaseResolver.is_cacheable`).
- `robots.txt` `Sitemap:` lines are built for every request and are no longer
  part of the cached body. Before, with `ROBOTS_CACHE_TTL > 0`, every host
  sharing a site ID got the host of the first request. Relative entries are
  made absolute like canonical URLs. They are also appended to the
  `ROBOTS_TXT_FALLBACK` body, so a fresh install still announces its sitemaps.
  New body cache key: `<prefix>:robots:body:<site_id>:v<gen>`.
  `RobotsTxt.render_body()` returns the body without the `Sitemap:` lines;
  `RobotsTxt.render(request)` is unchanged.
- Publishing `robots.txt` versions is safe under concurrency. Adding a version
  in the admin saves and publishes in one transaction that locks the scope's
  rows. Version numbers are unique per scope, enforced by the constraints
  `seo_suite_robots_unique_site_version` on `(site_id, version)` and the
  conditional `seo_suite_robots_unique_global_version` on `version` for
  all-sites rows. An add whose number was taken meanwhile, as can happen for
  the first version of a scope, is retried with the next number, up to
  `RobotsTxt.VERSION_ATTEMPTS` (5) times, each in a savepoint. An activation
  that loses a race shows an admin error ("Another version was published at
  the same time. Reload and try again.") instead of a server error; a version
  added in that case is kept, unpublished, in the history.
- `RobotsTxt.save(update_fields=["site_id"])` on an active row updates its
  `active_marker` too.
- The admin index of a contrib app (`/admin/seo_suite_seopath/`,
  `/admin/seo_suite_seoobject/`) no longer answers 404 for a user who has
  permissions on that app's models but none on core models.
- `seopath` and `seoobject` no longer accept two "all sites" rules (no site
  set) for the same path and language, or the same object and language. The
  existing unique constraints include the nullable `site_id`, and NULLs never
  collide, so duplicates could be saved and one was picked arbitrarily. New
  conditional constraints `seopath_unique_path_lang_all_sites` and
  `seoobject_unique_object_lang_all_sites` cover the rows without a site. The
  admin form reports the duplicate on every database; PostgreSQL and SQLite
  also enforce it in the database. MySQL and MariaDB have no partial indexes,
  so Django reports check warning `models.W036` there and only form-level
  validation (`full_clean()`) applies.
- `seopath` rules match under a sub-path deployment. With a script prefix
  (`SCRIPT_NAME="/app"`) a rule stored as the app-relative path (`/about/`)
  matches as well as one stored as the full path (`/app/about/`); when both
  exist with the same site and language, the full-path rule wins.
- `seoobject` no longer logs an exception on every request for an allowlisted
  model with a UUID or string primary key. `SeoObject.object_id` stays an
  integer column, so such objects get no rule and no query is made.
- `DEFAULT_SCHEMA_PROFILES` takes effect (it was documented but never read):
  the listed profiles are built at the global defaults layer (priority 10). A
  key that the page's object (`SEO_SCHEMA_PROFILES`) or view
  (`seo_schema_profiles`) already lists is skipped, so no block is emitted
  twice.
- An explicit empty `og_image` (`None` or `""`, e.g. `seo_og_image = ""` on a
  view) removes the image completely, including one from a lower layer's
  `og["image"]`; no image tags are rendered and `twitter:card` falls back to
  `summary`.
- `og=None` / `twitter=None` clear the lower layers' dict, and `jsonld=None` /
  `extra_head=None` drop the lower layers' entries, as the three-state rule
  promises. `{}` and `[]` still change nothing, and a higher layer can set
  values again after a clear.
- `og` and `twitter` keys whose value is `None` or `""` are dropped from the
  finalized metadata instead of being kept as empty entries.
- JSON-LD URLs (`WebSite` and `Organization` `url`, `BreadcrumbList` items,
  `Article`/`Person`/`WebPage` URLs) and the hreflang alternates from
  `build_hreflang_alternates` follow `CANONICAL_DOMAIN` and
  `FORCE_HTTPS_CANONICAL` like the canonical. They used
  `request.build_absolute_uri`, so behind a TLS-terminating proxy they were
  `http://` next to an `https://` canonical. `WebSite`/`Organization` also emit
  `url` without a request when `CANONICAL_DOMAIN` is set. `Article` and
  `Product` images are absolute; a value from an object's `get_schema_image`
  hook is still used verbatim.
- A protocol-relative URL (`//cdn.example.com/a.png`) is treated as absolute:
  it keeps its host (and gets `https:` when `FORCE_HTTPS_CANONICAL` is on)
  instead of being appended to the site's host.
- `SeoSitemap` computes `<loc>` through the resolver, so `SeoPath` and
  `SeoObject` canonical overrides reach the sitemap. The resolution skips the
  cache, the `seo_metadata_resolved` signal and JSON-LD building, so a schema
  profile that reads a related object no longer costs one query per item. A
  canonical on another domain than the sitemap's falls back to the item's
  default location. Items are resolved for the site Django's sitemap view
  passes in, so on a multi-site project each site's sitemap follows that
  site's rules; override `SeoSitemap.get_seo_site_id(site)` when
  `SITE_ID_RESOLVER` numbers sites differently from `django.contrib.sites`.
- `get_resolver()` rebuilds its instance when `RESOLVER_CLASS` changes from a
  subclass back to its base class.
- A custom `JSONLD_SERIALIZER` that returns a plain `str` is no longer
  HTML-escaped into `&quot;` inside the `<script>` element; `<`, `>` and `&`
  are escaped to `\u` forms and the result marked safe, as with the default.
- `get_schema_data` / `get_schema_image` hooks: the arity is decided from the
  signature instead of retrying on `TypeError`, so a `TypeError` raised inside
  a two-argument hook no longer calls it a second time. Hook errors are logged.
- An entry point in `seo_suite.extensions` that names a class is skipped with a
  warning instead of being instantiated.
- Docstrings: renderers and `seo_head_rendering` receivers get `request`, not
  `context`; `seo_metadata_resolved` kwargs are listed correctly.

### Removed

- The unused `seo_suite.providers.ProviderResult` dataclass. Nothing in the
  package produced or consumed it; use `Provider.cacheable` instead.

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

[Unreleased]: https://github.com/specivo/django-seo-suite/compare/v0.5.0...HEAD
[0.5.0]: https://github.com/specivo/django-seo-suite/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/specivo/django-seo-suite/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/specivo/django-seo-suite/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/specivo/django-seo-suite/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/specivo/django-seo-suite/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/specivo/django-seo-suite/releases/tag/v0.1.0
