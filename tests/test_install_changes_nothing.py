"""Installing or upgrading the package changes no existing response.

The rule: until the site owner takes a deliberate step (a setting, a middleware,
a template tag, a URL include), a site that upgrades from 0.4.0 serves the same
status, headers, ``<head>`` tags, robots.txt, sitemap index and sitemap pages.

``tests/install_changes_nothing/baseline/<variant>.json`` holds the responses
0.4.0 gave for the pages of ``tests/install_changes_nothing/scenario.py``
(recorded by ``capture.py`` on a checkout of the ``v0.4.0`` tag, with the same
Django). Each case here renders the same page on the current code and compares
every byte, after the normalisation documented in ``normalise.py``.

The four sitemap cases of the paged section are compared by the URLs they list
(``PAGED_CASES``): the one change kept on purpose. Each case runs twice: with
the 0.4.0 middleware, and with the two middlewares 0.5.0 adds
(``RobotsTagMiddleware``, ``RedirectMiddleware``) installed but not configured,
which must change nothing either.

``tests/install_changes_nothing/plain_site.py`` covers the other half: a project
that only adds the package to ``INSTALLED_APPS`` and migrates.
"""

from __future__ import annotations

import difflib
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
from django.apps import apps
from django.contrib.sitemaps import Sitemap
from django.db import connection, transaction
from django.test import Client, override_settings

from seo_suite.conf import DEFAULTS
from seo_suite.sitemaps import SeoSitemap

from .install_changes_nothing import scenario
from .install_changes_nothing.normalise import normalise, same_jsonld_key_order

HERE = Path(__file__).parent / "install_changes_nothing"
BASELINE_FILE = HERE / "baseline" / f"{scenario.variant()}.json"
BASELINE = json.loads(BASELINE_FILE.read_text(encoding="utf-8"))["responses"]

NEW_MIDDLEWARE = ["seo_suite.middleware.RobotsTagMiddleware", *scenario.MIDDLEWARE_040]
if apps.is_installed("seo_suite.contrib.redirects"):
    NEW_MIDDLEWARE.insert(0, "seo_suite.contrib.redirects.middleware.RedirectMiddleware")

MIDDLEWARE_SETS = {"middleware-040": scenario.MIDDLEWARE_040, "middleware-050-unconfigured": NEW_MIDDLEWARE}


def _render(case, middleware) -> dict:
    with override_settings(**scenario.settings_overrides(middleware)):
        scenario.build_data()
        if case.setup is not None:
            case.setup()
        return normalise(scenario.record(Client().get(case.path)))


def _diff(expected: str, actual: str) -> str:
    lines = difflib.unified_diff(
        expected.splitlines(keepends=True), actual.splitlines(keepends=True), "0.4.0", "now", n=1
    )
    return "".join(lines)


#: Cases compared by what they list, not byte for byte: the one change kept on purpose.
#: 0.4.0 resolved every item of a section to drop excluded ones before cutting pages;
#: 0.5.0 cuts pages from the raw items and filters each page (one page's items are
#: resolved per request). In a section larger than one page (50,000 URLs by default)
#: that has excluded items, a URL can move to a later page, a page can list fewer URLs
#: (none, if every item of it is excluded), and the index can list one more page. The
#: same URLs are listed, in the same order. ``ProductSitemap`` has ``limit = 3`` and
#: excluded items to show it.
PAGED_SECTION = "products"
PAGED_CASES = {"sitemap-index", "sitemap-products-p1", "sitemap-products-p2", "sitemap-products-p3"}

_LOC = re.compile(r"<loc>([^<]*)</loc>")
_INDEX_ENTRY = re.compile(r"<sitemap>.*?</sitemap>")


@pytest.mark.django_db
@pytest.mark.parametrize("middleware", list(MIDDLEWARE_SETS))
@pytest.mark.parametrize(
    "case", [case for case in scenario.active_cases() if case.name not in PAGED_CASES], ids=lambda case: case.name
)
def test_response_is_unchanged_from_040(case, middleware):
    expected = BASELINE[case.name]
    actual = _render(case, MIDDLEWARE_SETS[middleware])
    assert actual["status"] == expected["status"], case.path
    assert actual["headers"] == expected["headers"], case.path
    body = actual["body"]
    # The baseline was recorded on SQLite. MySQL/MariaDB JSON and PostgreSQL jsonb
    # store an object with its keys reordered (PostgreSQL: shorter keys first), so
    # JSON-LD read back from a JSONField (``extra_jsonld``) comes out in another
    # order. 0.4.0 stored it in the same JSONField, so it did the same there.
    if connection.vendor in ("mysql", "postgresql"):
        body = same_jsonld_key_order(expected["body"], body)
    assert body == expected["body"], _diff(expected["body"], body)


_LD = '<p>x</p><script type="application/ld+json">{}</script>'


@pytest.mark.parametrize(
    ("actual", "accepted"),
    [
        ('{"name": "A", "@type": "Thing"}', True),  # key order only: what MySQL and PostgreSQL do
        ('{"name": "B", "@type": "Thing"}', False),  # another value
        ('{"name": "\\u0041", "@type": "Thing"}', False),  # same JSON, other escaping
        ('{"name":"A", "@type": "Thing"}', False),  # other separators
        ('{"@type": "Thing"}', False),  # a key fewer
    ],
)
def test_jsonld_key_order_normalisation_accepts_only_a_key_order_change(actual, accepted):
    expected_body = _LD.format('{"@type": "Thing", "name": "A"}')
    actual_body = _LD.format(actual)
    assert (same_jsonld_key_order(expected_body, actual_body) == expected_body) is accepted


def test_jsonld_key_order_normalisation_leaves_other_bytes_alone():
    expected_body = _LD.format('{"@type": "Thing", "name": "A"}')
    actual_body = _LD.format('{"name": "A", "@type": "Thing"}').replace("<p>x</p>", "<p>y</p>")
    assert same_jsonld_key_order(expected_body, actual_body) == expected_body.replace("<p>x</p>", "<p>y</p>")


def _locs(bodies) -> list[str]:
    """Every ``<loc>`` of ``bodies``, in order."""
    return [loc for body in bodies for loc in _LOC.findall(body)]


@pytest.mark.django_db
@pytest.mark.parametrize("middleware", list(MIDDLEWARE_SETS))
def test_paged_section_lists_the_same_urls_in_the_same_order(middleware):
    baseline_pages = [BASELINE[f"sitemap-products-p{n}"] for n in (1, 2, 3)]
    baseline_pages = [page for page in baseline_pages if page["status"] == 200]
    pages = []
    for number in range(1, 10):
        case = scenario.Case(f"page-{number}", f"/sitemap-{PAGED_SECTION}.xml?p={number}")
        with transaction.atomic():
            page = _render(case, MIDDLEWARE_SETS[middleware])
            transaction.set_rollback(True)
        if page["status"] != 200:
            assert page["status"] == 404
            break
        assert page["headers"] == baseline_pages[0]["headers"]
        pages.append(page)
    assert _locs(page["body"] for page in pages) == _locs(page["body"] for page in baseline_pages)


@pytest.mark.django_db
@pytest.mark.parametrize("middleware", list(MIDDLEWARE_SETS))
def test_index_lists_the_same_sections_and_more_pages_only_of_the_paged_section(middleware):
    expected = BASELINE["sitemap-index"]
    case = next(case for case in scenario.CASES if case.name == "sitemap-index")
    actual = _render(case, MIDDLEWARE_SETS[middleware])
    assert (actual["status"], actual["headers"]) == (expected["status"], expected["headers"])
    known = set(_INDEX_ENTRY.findall(expected["body"]))
    extra = [entry for entry in _INDEX_ENTRY.findall(actual["body"]) if entry not in known]
    assert all(f"/sitemap-{PAGED_SECTION}.xml?p=" in entry for entry in extra), extra
    body = actual["body"]
    for entry in extra:
        body = body.replace(entry, "", 1)
    assert body == expected["body"], _diff(expected["body"], body)


def test_baseline_covers_every_case():
    assert sorted(BASELINE) == sorted(case.name for case in scenario.active_cases())


def test_baseline_was_recorded_on_040():
    assert json.loads(BASELINE_FILE.read_text(encoding="utf-8"))["package_version"] == "0.4.0"


def test_sitemap_page_size_is_djangos():
    """Page URLs of a section can't move: the default page size is Django's (50,000)."""
    assert SeoSitemap().limit == Sitemap.limit == 50_000


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("INDEXING_GUARD", False),
        ("ROBOTS_HEADER_RULES", []),
        ("ROBOTS_HEADER_FROM_METADATA", False),
        ("VERIFICATION", {}),
        ("SITEMAPS", {}),
        ("SITEMAP_HIDDEN", {}),
        ("SITEMAP_EXCLUDE", []),
        ("SITEMAP_PAGE_SIZE", None),
        ("ROBOTS_NORMALISE", False),
        ("REDIRECTS_REGEX", False),
    ],
)
def test_new_settings_default_to_off(key, value):
    assert DEFAULTS[key] == value


def test_sitemap_options_default_to_040():
    sitemap = SeoSitemap()
    assert sitemap.image_fields == ()
    assert sitemap.exclude_cross_host_canonical is False
    assert sitemap.lastmod_cleanup is False
    assert sitemap.location_cleanup is False


def test_plain_site_that_only_installs_the_package_is_byte_identical(tmp_path):
    """A project adding the package to INSTALLED_APPS and migrating serves the same bytes.

    Runs ``plain_site.py`` twice in a fresh interpreter: without the package,
    and with ``seo_suite`` and its contrib apps installed and every migration
    applied. The project's own views (a template page, a 404, its own
    robots.txt and Django sitemap, a JSON view, a redirect, the admin login
    page) must answer byte for byte the same.
    """
    script = HERE / "plain_site.py"
    root = Path(__file__).resolve().parent.parent

    def run(mode: str) -> dict:
        out = subprocess.run(
            [sys.executable, str(script), mode, str(tmp_path / f"{mode}.sqlite3")],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        assert out.returncode == 0, out.stderr
        return json.loads(out.stdout)

    without = run("without")
    with_package = run("with")
    assert with_package["migrated"], "the package's migrations did not run"
    assert without["migrated"] == []
    # No system check error either: one would stop runserver and migrate. (Warnings such as
    # W001, "no seo context processor", only report the steps not taken yet.)
    assert with_package["checks"] == without["checks"]
    assert with_package["responses"].keys() == without["responses"].keys()
    for name, expected in without["responses"].items():
        actual = with_package["responses"][name]
        assert actual["status"] == expected["status"], name
        assert actual["headers"] == expected["headers"], name
        assert actual["body"] == expected["body"], _diff(expected["body"], actual["body"])
