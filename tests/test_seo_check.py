"""seo_check: rules (a positive and a negative case each), modes, containment, chunked runs, exit codes."""

from __future__ import annotations

import io
import json
import logging
import os
import subprocess
import sys
import tracemalloc
from pathlib import Path

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings

from seo_suite.checking import Finding, Page, Rule, rule_registry
from seo_suite.checking.config import CheckSettings, settings_errors, settings_warnings
from seo_suite.checking.rules.hreflang import code_problem
from seo_suite.checking.workfile import CheckWorkFile
from tests import check_urls
from tests.check_urls import HOST, PAGES, ROBOTS, SITEMAP_PATHS, Spec
from tests.testapp.models import ProbeTick

SECTION = {"pages": "tests.check_urls.PathSitemap"}


def check_settings(**seo):
    from django.conf import settings

    checks = seo.pop("CHECKS", {})
    return override_settings(
        ROOT_URLCONF="tests.check_urls",
        ALLOWED_HOSTS=[HOST, "alt.example.com"],
        SEO_SUITE={**settings.SEO_SUITE, "SITEMAPS": SECTION, "CANONICAL_DOMAIN": HOST, "CHECKS": checks, **seo},
    )


@pytest.fixture(autouse=True)
def reset():
    PAGES.clear()
    SITEMAP_PATHS.clear()
    ROBOTS.update(status=200, text="User-agent: *\nDisallow: /private/\n")
    check_urls.COMMITTED.clear()
    yield
    PAGES.clear()
    SITEMAP_PATHS.clear()


@pytest.fixture
def site():
    with check_settings():
        yield


def pages(sitemap=(), **others):
    """``pages(sitemap={"/a/": Spec()}, ...)``: fill the test site."""
    for path, spec in dict(sitemap).items():
        PAGES[path] = spec
        SITEMAP_PATHS.append(path)
    for name, spec in others.items():
        PAGES[name] = spec


def seo_check(*args, tmp_path=None, expect=None):
    """Run the command with JSON Lines output; ``(exit code, findings, stdout, stderr)``."""
    from seo_suite.management.commands.seo_check import Command

    _site_domain(SITE_DOMAIN["domain"])
    command = Command()
    out, err = io.StringIO(), io.StringIO()
    output = []
    if "--format" not in args:
        args = (*args, "--format", "jsonl")
    call_command(command, *args, stdout=out, stderr=err)
    text = out.getvalue()
    if "--output" in args:
        text = Path(args[args.index("--output") + 1]).read_text(encoding="utf-8")
    if "jsonl" in args:
        output = [json.loads(line) for line in text.splitlines() if line.startswith("{")]
    if expect is not None:
        assert command.exit_code == expect, out.getvalue() + err.getvalue()
    return command.exit_code, output, out.getvalue(), err.getvalue()


#: The Site's domain in the sites variant (``sitemap.url_not_canonical_host`` reads it).
SITE_DOMAIN = {"domain": HOST}


def _site_domain(domain: str) -> None:
    from django.apps import apps

    if apps.is_installed("django.contrib.sites"):
        from django.contrib.sites.models import Site

        Site.objects.update_or_create(pk=1, defaults={"domain": domain, "name": domain})
        Site.objects.clear_cache()


def findings(*args, rule=None):
    _code, found, _out, _err = seo_check("--source", "sitemaps", "--source", "tests.check_urls.extra_paths", *args)
    return [f for f in found if rule is None or f["rule"] == rule]


def urls(found) -> set[str]:
    return {f["url"].replace(f"https://{HOST}", "") if f["url"] else None for f in found}


# ======================================================================================
# Rules: a positive and a negative case each (render mode unless said)
# ======================================================================================
@pytest.mark.django_db
class TestResponseRules:
    def test_error(self, site):
        pages(sitemap={"/gone/": Spec(status=404), "/ok/": Spec()}, **{"/off/": Spec(status=404)})
        assert urls(findings(rule="response.error")) == {"/gone/"}

    def test_server_error_severity_depends_on_the_sitemap(self, site):
        pages(sitemap={"/boom/": Spec()}, **{"/other/": Spec(status=503), "/fine/": Spec()})
        found = {f["url"].replace(f"https://{HOST}", ""): f["severity"] for f in findings(rule="response.server_error")}
        assert found == {"/boom/": "error", "/other/": "warning"}

    def test_redirect(self, site):
        pages(sitemap={"/moved/": Spec(status=301, headers={"Location": "/new/"}), "/ok/": Spec()})
        pages(**{"/also-moved/": Spec(status=302, headers={"Location": "/x/"})})
        found = findings(rule="response.redirect")
        assert urls(found) == {"/moved/"} and found[0]["detail"]["location"] == "/new/"

    def test_too_large(self):
        with check_settings(CHECKS={"MAX_PAGE_BYTES": 300}):
            pages(sitemap={"/big/": Spec(body="x" * 1000), "/small/": Spec(body="")})
            found = findings()
        assert urls([f for f in found if f["rule"] == "response.too_large"]) == {"/big/"}
        assert not [f for f in found if f["url"].endswith("/big/") and f["rule"] != "response.too_large"]


@pytest.mark.django_db
class TestTitleAndDescriptionRules:
    def test_title_missing(self, site):
        pages(sitemap={"/none/": Spec(title=""), "/ok/": Spec(), "/hidden/": Spec(title="", robots="noindex")})
        found = findings(rule="title.missing")
        assert urls(found) == {"/none/"} and found[0]["severity"] == "error"

    def test_title_missing_ignores_non_html(self, site):
        pages(sitemap={"/file.pdf": Spec(raw="%PDF", content_type="application/pdf")})
        assert findings(rule="title.missing") == []

    def test_title_multiple(self, site):
        pages(sitemap={"/two/": Spec(titles=("One title here", "Two titles here")), "/one/": Spec()})
        assert urls(findings(rule="title.multiple")) == {"/two/"}

    def test_title_duplicate(self, site):
        same = "The very same title on both"
        pages(
            sitemap={"/a/": Spec(title=same), "/b/": Spec(title=same.upper() + "  "), "/c/": Spec()},
            **{"/d/": Spec(title=same, robots="noindex")},  # noindex pages are not duplicates
        )
        found = findings(rule="title.duplicate")
        assert urls(found) == {"/a/", "/b/"} and found[0]["detail"]["count"] == 2

    def test_title_length(self, site):
        pages(sitemap={"/short/": Spec(title="Tiny"), "/ok/": Spec()})
        found = findings(rule="title.length")
        assert urls(found) == {"/short/"} and found[0]["severity"] == "info"

    def test_title_length_bounds_are_configurable(self):
        with check_settings(CHECKS={"TITLE_LENGTH": (1, 200)}):
            pages(sitemap={"/short/": Spec(title="Tiny")})
            assert findings(rule="title.length") == []

    def test_description_missing(self, site):
        pages(sitemap={"/none/": Spec(description=""), "/ok/": Spec()})
        found = findings(rule="description.missing")
        assert urls(found) == {"/none/"} and found[0]["severity"] == "info"

    def test_description_duplicate(self, site):
        text = "One description used on two different pages of the site, word for word."
        pages(sitemap={"/a/": Spec(description=text), "/b/": Spec(description=text), "/c/": Spec()})
        assert urls(findings(rule="description.duplicate")) == {"/a/", "/b/"}

    def test_description_length(self, site):
        pages(sitemap={"/short/": Spec(description="Short."), "/ok/": Spec()})
        assert urls(findings(rule="description.length")) == {"/short/"}


@pytest.mark.django_db
class TestCanonicalRules:
    def test_missing(self, site):
        pages(sitemap={"/none/": Spec(canonical=None), "/ok/": Spec()})
        assert urls(findings(rule="canonical.missing")) == {"/none/"}

    def test_multiple_only_with_different_targets(self, site):
        a, b = f"https://{HOST}/two/", f"https://{HOST}/other/"
        pages(sitemap={"/two/": Spec(canonicals=(a, b)), "/same/": Spec(canonicals=(f"https://{HOST}/same/",) * 2)})
        assert urls(findings(rule="canonical.multiple")) == {"/two/"}

    def test_relative(self, site):
        pages(sitemap={"/rel/": Spec(canonical="/rel/"), "/ok/": Spec()})
        assert urls(findings(rule="canonical.relative")) == {"/rel/"}

    def test_insecure(self, site):
        pages(sitemap={"/http/": Spec(canonical=f"http://{HOST}/http/"), "/ok/": Spec()})
        assert urls(findings(rule="canonical.insecure")) == {"/http/"}

    def test_unknown_host(self, site):
        pages(
            sitemap={
                "/far/": Spec(canonical="https://elsewhere.example/far/"),
                "/alt/": Spec(canonical="https://alt.example.com/alt/"),  # in ALLOWED_HOSTS
            }
        )
        assert urls(findings(rule="canonical.unknown_host")) == {"/far/"}

    def test_target_bad(self, site):
        pages(
            sitemap={
                "/to-gone/": Spec(canonical=f"https://{HOST}/gone/"),
                "/to-noindex/": Spec(canonical=f"https://{HOST}/noindexed/"),
                "/to-moved/": Spec(canonical=f"https://{HOST}/moved/"),
                "/to-good/": Spec(canonical=f"https://{HOST}/good/"),
            },
            **{
                "/noindexed/": Spec(robots="noindex"),
                "/moved/": Spec(status=301, headers={"Location": "/good/"}),
                "/good/": Spec(),
            },
        )
        found = {f["url"].replace(f"https://{HOST}", ""): f for f in findings("--select", "canonical.target_bad")}
        assert set(found) == {"/to-gone/", "/to-noindex/", "/to-moved/"}
        assert found["/to-gone/"]["detail"]["status"] == 404 and found["/to-noindex/"]["detail"]["noindex"]

    def test_target_is_asked_for_once(self, site, monkeypatch):
        from seo_suite.adoption.fetch import InProcessFetcher

        asked = []
        real = InProcessFetcher.fetch_response
        monkeypatch.setattr(InProcessFetcher, "fetch_response", lambda self, t: asked.append(t) or real(self, t))
        pages(sitemap={f"/p{n}/": Spec(canonical=f"https://{HOST}/gone/") for n in range(5)})
        assert len(findings(rule="canonical.target_bad")) == 5
        assert asked.count("/gone/") == 1

    def test_not_self_in_sitemap(self, site):
        pages(sitemap={"/copy/": Spec(canonical=f"https://{HOST}/original/"), "/ok/": Spec()})
        pages(**{"/original/": Spec(), "/copy2/": Spec(canonical=f"https://{HOST}/original/")})
        assert urls(findings(rule="canonical.not_self_in_sitemap")) == {"/copy/"}


@pytest.mark.django_db
class TestRobotsRules:
    def test_noindex_in_sitemap_by_meta_or_header(self, site):
        pages(
            sitemap={
                "/meta/": Spec(robots="noindex"),
                "/header/": Spec(headers={"X-Robots-Tag": "noindex"}),
                "/googlebot/": Spec(headers={"X-Robots-Tag": "googlebot: noindex"}),
                "/ok/": Spec(),
            },
            **{"/outside/": Spec(robots="noindex")},
        )
        found = findings(rule="robots.noindex_in_sitemap")
        assert urls(found) == {"/meta/", "/header/", "/googlebot/"} and found[0]["severity"] == "warning"

    def test_blocked_in_sitemap(self, site):
        ROBOTS["text"] = "User-agent: *\nDisallow: /private/\n\nUser-agent: Bingbot\nDisallow: /bing/\n"
        pages(sitemap={"/private/a/": Spec(), "/bing/a/": Spec(), "/open/": Spec()}, **{"/private/b/": Spec()})
        found = {f["url"].replace(f"https://{HOST}", ""): f for f in findings(rule="robots.blocked_in_sitemap")}
        assert set(found) == {"/private/a/", "/bing/a/"}
        assert found["/bing/a/"]["detail"]["crawlers"] == ["Bingbot"] and found["/bing/a/"]["severity"] == "error"

    def test_noindex_blocked(self, site):
        pages(**{"/private/n/": Spec(robots="noindex"), "/private/i/": Spec(), "/n/": Spec(robots="noindex")})
        assert urls(findings(rule="robots.noindex_blocked")) == {"/private/n/"}

    def test_conflict(self, site):
        pages(
            sitemap={
                "/both/": Spec(robots="index, noindex"),
                "/disagree/": Spec(robots="noindex", headers={"X-Robots-Tag": "index"}),
                "/agree/": Spec(robots="noindex", headers={"X-Robots-Tag": "noindex"}),
            }
        )
        found = {f["url"].replace(f"https://{HOST}", ""): f["severity"] for f in findings(rule="robots.conflict")}
        assert found == {"/both/": "warning", "/disagree/": "info"}

    def test_nofollow_page(self, site):
        pages(sitemap={"/nf/": Spec(robots="nofollow"), "/ok/": Spec(), "/none/": Spec(robots="none")})
        assert urls(findings(rule="robots.nofollow_page")) == {"/nf/"}

    def test_unavailable_after_past(self, site):
        pages(
            sitemap={
                "/old/": Spec(robots="unavailable_after: 2001-01-01"),
                "/later/": Spec(robots="unavailable_after: 2999-01-01"),
            }
        )
        assert urls(findings(rule="robots.unavailable_after_past")) == {"/old/"}

    @pytest.mark.parametrize(("status", "found"), [(500, True), (429, True), (404, False), (200, False)])
    def test_txt_unavailable(self, site, status, found):
        ROBOTS["status"] = status
        pages(sitemap={"/ok/": Spec()})
        result = findings(rule="robots.txt_unavailable")
        assert bool(result) is found
        if found:
            assert result[0]["url"] is None and result[0]["severity"] == "error"

    def test_robots_404_allows_everything(self, site):
        ROBOTS["status"] = 404
        pages(sitemap={"/private/a/": Spec()})
        assert findings(rule="robots.blocked_in_sitemap") == []


@pytest.mark.django_db
class TestHreflangRules:
    def test_codes(self):
        assert code_problem("en") is None and code_problem("en-GB") is None and code_problem("zh-Hant-TW") is None
        assert code_problem("x-default") is None and code_problem("es-419") is None
        assert "ISO 639-1" in code_problem("jp")
        assert "GB" in code_problem("en-UK")
        assert code_problem("en_US") is not None and code_problem("english") is not None

    def _set(self, *paths, **extra):
        """Every path lists every path (and x-default), so the set is complete."""
        links = tuple((f"l{n}" if False else lang, f"https://{HOST}{p}") for n, (lang, p) in enumerate(paths))
        return {p: Spec(hreflang=links + (("x-default", f"https://{HOST}{paths[0][1]}"),), **extra) for _l, p in paths}

    def test_complete_set_is_clean(self, site):
        pages(sitemap=self._set(("en", "/en/"), ("de", "/de/")))
        assert [f for f in findings() if f["rule"].startswith("hreflang")] == []

    def test_invalid(self, site):
        pages(
            sitemap={
                "/a/": Spec(
                    hreflang=(("jp", f"https://{HOST}/a/"), ("en", "/relative/"), ("en-GB", f"https://{HOST}/a/"))
                )
            }
        )
        found = findings(rule="hreflang.invalid")
        assert sorted(f["detail"]["hreflang"] for f in found) == ["en", "jp"]

    def test_no_self(self, site):
        pages(sitemap={"/a/": Spec(hreflang=(("de", f"https://{HOST}/de/a/"),)), **self._set(("en", "/en/"))})
        assert urls(findings(rule="hreflang.no_self")) == {"/a/"}

    def test_no_return(self, site):
        pages(
            sitemap={
                "/en/": Spec(hreflang=(("en", f"https://{HOST}/en/"), ("de", f"https://{HOST}/de/"))),
                "/de/": Spec(hreflang=(("de", f"https://{HOST}/de/"),)),  # does not list /en/
            },
            **{
                "/fr/": Spec(hreflang=(("fr", f"https://{HOST}/fr/"), ("it", f"https://{HOST}/it/")))
            },  # /it/ not checked
        )
        found = findings(rule="hreflang.no_return")
        assert urls(found) == {"/en/"} and found[0]["detail"]["target"] == f"https://{HOST}/de/"

    def test_no_x_default(self, site):
        pages(sitemap={"/en/": Spec(hreflang=(("en", f"https://{HOST}/en/"),)), **self._set(("de", "/de/"))})
        assert urls(findings(rule="hreflang.no_x_default")) == {"/en/"}


@pytest.mark.django_db
class TestSitemapAndIndexingRules:
    def test_missing_indexable(self, site):
        pages(sitemap={"/in/": Spec()}, **{"/out/": Spec(), "/out-noindex/": Spec(robots="noindex")})
        found = findings(rule="sitemap.missing_indexable")
        assert urls(found) == {"/out/"}

    def test_missing_indexable_needs_the_sitemaps(self, site):
        pages(**{"/out/": Spec()})
        _code, found, _out, _err = seo_check("--source", "tests.check_urls.extra_paths")
        assert [f for f in found if f["rule"] == "sitemap.missing_indexable"] == []

    def test_url_not_canonical_host(self):
        from seo_suite.checking.rules.sitemap import NotCanonicalHost

        with check_settings():
            run = _FakeRun()
            listed = Page(url=f"https://{HOST}/a/", path="/a/", mode="render", status=200, in_sitemap=True)
            other = Page(**{**listed.__dict__, "listed_host": "old.example.com"})  # a stale Site domain
            same = Page(**{**listed.__dict__, "listed_host": HOST})
            rule = NotCanonicalHost()
            assert list(rule.check_page(listed, run)) == [] and list(rule.check_page(same, run)) == []
            assert [f.rule_id for f in rule.check_page(other, run)] == ["sitemap.url_not_canonical_host"]

    def test_guard_active(self, site):
        pages(sitemap={"/ok/": Spec()})
        assert findings(rule="indexing.guard_active") == []
        with check_settings(INDEXING_GUARD=True):
            found = findings(rule="indexing.guard_active")
        assert len(found) == 1 and found[0]["url"] is None


class _FakeRun:
    host = HOST
    secure = True
    settings = CheckSettings({})


# ======================================================================================
# Modes
# ======================================================================================
@pytest.mark.django_db
class TestModes:
    def test_render_mode_reports_a_missing_title(self, site):
        pages(sitemap={"/none/": Spec(title="")})
        assert urls(findings("--mode", "render", rule="title.missing")) == {"/none/"}

    def test_resolve_mode_reports_a_noindex_url_in_the_sitemap(self):
        from django.conf import settings

        with check_settings(DEFAULTS={**settings.SEO_SUITE.get("DEFAULTS", {}), "robots": "noindex, follow"}):
            pages(sitemap={"/a/": Spec()})
            found = findings("--mode", "resolve")
        assert urls([f for f in found if f["rule"] == "robots.noindex_in_sitemap"]) == {"/a/"}
        assert not [f for f in found if f["rule"].startswith("response.")]  # no status in resolve mode

    def test_resolve_mode_refuses_writes(self, site):
        from seo_suite.providers import PRECEDENCE_PATH, Provider
        from seo_suite.providers.registry import provider_registry

        class Writer(Provider):
            priority = PRECEDENCE_PATH + 1

            def provide(self, context):
                ProbeTick.objects.create(ticks=3)

        provider_registry.register(Writer())
        try:
            pages(sitemap={"/a/": Spec()})
            found = findings("--mode", "resolve", rule="internal.write_refused")
        finally:
            provider_registry.unregister(Writer)
        assert urls(found) == {"/a/"} and ProbeTick.objects.count() == 0

    def test_http_mode_reads_x_robots_tag(self, site, monkeypatch):
        opener = _PagesOpener()
        monkeypatch.setattr("seo_suite.adoption.fetch.build_opener", lambda **kwargs: opener)
        pages(sitemap={"/hdr/": Spec(headers={"X-Robots-Tag": "noindex"}), "/ok/": Spec()})
        _code, found, _out, _err = seo_check("--base-url", f"https://{HOST}", "--url", "/hdr/", "--url", "/ok/")
        assert (
            urls([f for f in found if f["rule"] == "robots.conflict" or f["rule"] == "robots.nofollow_page"]) == set()
        )
        _code, found, _out, _err = seo_check("--base-url", f"https://{HOST}", "--source", "sitemaps", "--rate", "1000")
        assert urls([f for f in found if f["rule"] == "robots.noindex_in_sitemap"]) == {"/hdr/"}
        assert all(request.get_header("User-agent").startswith("django-seo-suite-check/") for request in opener.seen)

    def test_http_mode_failed_fetch(self, site, monkeypatch):
        opener = _PagesOpener(fail={"/down/"})
        monkeypatch.setattr("seo_suite.adoption.fetch.build_opener", lambda **kwargs: opener)
        _code, found, _out, _err = seo_check("--base-url", f"https://{HOST}", "--url", "/down/", "--rate", "1000")
        assert [f["rule"] for f in found if f["rule"].startswith("response.")] == ["response.failed"]


class _PagesOpener:
    """Answers urllib requests from ``PAGES`` like the URLconf does."""

    def __init__(self, fail=()):
        self.fail = set(fail)
        self.seen = []

    def open(self, request, timeout=None):
        import urllib.error
        from email.message import Message
        from urllib.parse import urlsplit

        self.seen.append(request)
        path = urlsplit(request.full_url).path
        if path in self.fail:
            raise OSError("connection refused")
        if path == "/robots.txt":
            spec = Spec(status=ROBOTS["status"], raw=ROBOTS["text"], content_type="text/plain")
        else:
            spec = PAGES.get(path) or Spec(status=404, raw="<title>Not found</title>")
        headers = Message()
        headers["Content-Type"] = spec.content_type
        for name, value in spec.headers.items():
            headers[name] = value
        response = _Response(spec.status, headers, check_urls.render(path, spec).encode())
        if spec.status >= 300:
            raise urllib.error.HTTPError(request.full_url, spec.status, "x", headers, response)
        return response


class _Response(io.BytesIO):
    def __init__(self, status, headers, body):
        super().__init__(body)
        self.status, self.headers = status, headers

    def getcode(self):
        return self.status


# ======================================================================================
# Sources
# ======================================================================================
@pytest.mark.django_db
class TestSources:
    def test_url_in_two_sources_is_checked_once_with_both_origins(self, site):
        pages(sitemap={"/a/": Spec(title="")})
        found = findings("--select", "title.missing")  # extra_paths does not list /a/, so add it twice by hand
        assert len(found) == 1
        code, found, _out, _err = seo_check("--url", "/a/", "--url", "/a/", "--select", "title")
        assert len([f for f in found if f["rule"] == "title.missing"]) == 1

    def test_i18n_sitemaps_are_found(self, tmp_path):
        from seo_suite.checking.sources import build_sources

        with check_settings(SITEMAPS={"pages": "tests.test_seo_check.I18nSitemap"}):
            SITEMAP_PATHS.extend(["/a/"])
            [source] = build_sources(
                ["sitemaps"], urls=[], url_files=[],
                sitemap_options={"host": HOST, "protocol": "https", "include_hidden": False},
            )  # fmt: skip
            targets = sorted(e.target for _cp, entries in source.batches(None) for e in entries)
        assert targets == ["/en/a/", "/ru/a/", "/th/a/"]

    def test_seopath_source(self):
        from django.apps import apps

        if not apps.is_installed("seo_suite.contrib.seopath"):
            pytest.skip("needs seo_suite.contrib.seopath")
        from seo_suite.contrib.seopath.models import SeoPath

        SeoPath.objects.create(path="/rule/", title="")
        with check_settings():
            pages(**{"/rule/": Spec(title="")})
            _code, found, _out, _err = seo_check("--source", "seopath")
        assert urls([f for f in found if f["rule"] == "title.missing"]) == {"/rule/"}

    def test_urls_file(self, site, tmp_path):
        listing = tmp_path / "urls.txt"
        listing.write_text("# comment\n/none/\nhttps://www.example.com/ok/\n", encoding="utf-8")
        pages(**{"/none/": Spec(title=""), "/ok/": Spec()})
        _code, found, _out, _err = seo_check("--urls-file", str(listing))
        assert urls([f for f in found if f["rule"] == "title.missing"]) == {"/none/"}

    def test_a_source_that_writes_stops_the_run(self, site):
        with pytest.raises(CommandError, match="read-only") as info:
            seo_check("--source", "tests.check_urls.writing_source")
        assert info.value.returncode == 2 and ProbeTick.objects.count() == 0

    def test_hidden_sections_are_skipped_unless_asked(self, tmp_path):
        with check_settings(SITEMAP_HIDDEN={"secret_path": "a-very-long-and-secret-path-xyz", "sections": ["pages"]}):
            pages(sitemap={"/none/": Spec(title="")})
            _code, found, _out, err = seo_check("--source", "sitemaps")
            assert found == [] and "hidden sitemap section" in err
            _code, found, _out, _err = seo_check("--source", "sitemaps", "--show-hidden")
        assert urls([f for f in found if f["rule"] == "title.missing"]) == {"/none/"}

    def test_sample_per_pattern(self, site):
        pages(sitemap={f"/p{n}/": Spec(title="") for n in range(10)})
        _code, found, _out, err = seo_check("--source", "sitemaps", "--sample-per-pattern", "3", "--select", "title")
        assert len(found) == 3


from seo_suite.sitemaps import SeoSitemap  # noqa: E402


class I18nSitemap(SeoSitemap):
    i18n = True

    def items(self):
        return list(SITEMAP_PATHS)

    def location(self, item):
        from django.utils.translation import get_language

        return f"/{get_language()}{item}"


# ======================================================================================
# Containment (render mode writes nothing)
# ======================================================================================
@pytest.mark.django_db
class TestContainment:
    def test_a_get_view_that_writes_leaves_no_row_and_sends_no_mail(self, site):
        from django.core import mail

        sent = len(mail.outbox)
        pages(sitemap={"/writes/": Spec()})
        findings()
        assert ProbeTick.objects.count() == 0 and check_urls.COMMITTED == [] and len(mail.outbox) == sent

    def test_a_500_sends_no_admin_mail(self, site, caplog):
        pages(sitemap={"/boom/": Spec()})
        with caplog.at_level(logging.ERROR, logger="django.request"):
            assert urls(findings(rule="response.server_error")) == {"/boom/"}
        assert not [r for r in caplog.records if r.name == "django.request"]

    def test_the_404_log_ignores_check_requests(self):
        from django.apps import apps
        from django.conf import settings

        if not apps.is_installed("seo_suite.contrib.redirects"):
            pytest.skip("needs seo_suite.contrib.redirects")
        from seo_suite.contrib.redirects.models import NotFoundPath

        with check_settings(NOT_FOUND_LOG=True), override_settings(MIDDLEWARE=settings.MIDDLEWARE):
            _code, found, _out, _err = seo_check("--url", "/nowhere/")
        assert NotFoundPath.objects.count() == 0

    def test_requests_carry_the_marker_and_the_check_user_agent(self, site, monkeypatch):
        from seo_suite.adoption.fetch import InProcessFetcher

        seen = []
        real = InProcessFetcher._get

        def spy(self, target):
            environ = self.factory.get(target, secure=True, SEO_SUITE_CHECK="1").environ
            seen.append(environ)
            return real(self, target)

        monkeypatch.setattr(InProcessFetcher, "_get", spy)
        pages(sitemap={"/a/": Spec()})
        findings()
        assert seen and all(e["SEO_SUITE_CHECK"] == "1" for e in seen)
        assert all(e["HTTP_USER_AGENT"].startswith("django-seo-suite-check/") for e in seen)


# ======================================================================================
# Chunked runs, lease, exit codes
# ======================================================================================
def _site_with_everything():
    same = "The very same title on many pages"
    sitemap = {f"/p{n}/": Spec(title=same if n % 3 == 0 else None) for n in range(20)}
    sitemap["/en/"] = Spec(hreflang=(("en", f"https://{HOST}/en/"), ("de", f"https://{HOST}/de/")))
    sitemap["/gone/"] = Spec(status=404)
    pages(sitemap=sitemap, **{"/de/": Spec(hreflang=(("de", f"https://{HOST}/de/"),)), "/x/": Spec(title="")})


def _key(finding):
    return json.dumps(finding, sort_keys=True)


@pytest.mark.django_db
class TestChunks:
    def test_chunked_run_equals_single_run(self, site, tmp_path):
        _site_with_everything()
        _code, single, _out, _err = seo_check("--source", "sitemaps", "--source", "tests.check_urls.extra_paths")
        out, state = tmp_path / "f.jsonl", tmp_path / "check.sqlite3"
        args = ("--source", "sitemaps", "--source", "tests.check_urls.extra_paths", "--state", str(state))
        runs = 0
        while True:
            runs += 1
            code, _found, stdout, _err = seo_check(*args, "--limit", "7", "--output", str(out))
            if "run the same command again" not in stdout:
                break
            assert code == 0
        chunked = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
        assert runs == 4  # 23 URLs, 7 a run
        assert sorted(map(_key, chunked)) == sorted(map(_key, single))
        assert {"hreflang.no_return", "title.duplicate", "response.error"} <= {f["rule"] for f in chunked}

    def test_a_finished_cycle_starts_again(self, site, tmp_path):
        pages(sitemap={"/none/": Spec(title="")})
        out, state = tmp_path / "f.jsonl", tmp_path / "s.sqlite3"
        for _ in range(2):
            code, _f, _o, _e = seo_check("--source", "sitemaps", "--state", str(state), "--output", str(out))
            assert code == 1
            assert len(out.read_text(encoding="utf-8").splitlines()) == 1  # the new cycle replaced the old file

    def test_a_second_copy_exits_0(self, site, tmp_path):
        state = tmp_path / "s.sqlite3"
        holder = CheckWorkFile(state)
        holder.acquire(600)
        try:
            pages(sitemap={"/none/": Spec(title="")})
            code, found, out, _err = seo_check("--source", "sitemaps", "--state", str(state), "--format", "text")
        finally:
            holder.close()
        assert code == 0 and "holds the work file" in out

    def test_partial_run_without_state(self, site):
        pages(sitemap={f"/p{n}/": Spec(title="") for n in range(5)})
        code, found, out, _err = seo_check("--source", "sitemaps", "--limit", "2", "--format", "text")
        assert code == 1 and "partial: 2 of 5 URLs" in out

    def test_changed_options_are_refused(self, site, tmp_path):
        state = tmp_path / "s.sqlite3"
        pages(sitemap={f"/p{n}/": Spec() for n in range(5)})
        seo_check("--source", "sitemaps", "--state", str(state), "--limit", "1")
        with pytest.raises(CommandError, match="other options") as info:
            seo_check("--source", "sitemaps", "--state", str(state), "--mode", "resolve")
        assert info.value.returncode == 2
        seo_check("--source", "sitemaps", "--state", str(state), "--mode", "resolve", "--restart")


@pytest.mark.django_db
class TestExitCodesAndOutput:
    def test_exit_codes(self, site):
        pages(sitemap={"/none/": Spec(title=""), "/short/": Spec(title="Tiny")})
        assert seo_check("--source", "sitemaps")[0] == 1
        assert seo_check("--source", "sitemaps", "--fail-on", "never")[0] == 0
        assert seo_check("--source", "sitemaps", "--ignore", "title.missing")[0] == 0
        assert seo_check("--source", "sitemaps", "--ignore", "title.missing", "--fail-on", "info")[0] == 1

    def test_clean_site_exits_0(self, site):
        pages(sitemap={"/ok/": Spec()})
        code, found, _out, _err = seo_check("--source", "sitemaps")
        assert code == 0 and found == []

    @pytest.mark.parametrize(
        "args",
        [
            ("--mode", "http"),
            ("--base-url", "ftp://x"),
            ("--select", "nosuch.rule"),
            ("--host", "evil.example"),
            ("--language", "xx"),
            ("--restart",),
            ("--urls-file", "/no/such/file"),
        ],
    )
    def test_usage_errors_exit_2(self, site, args):
        with pytest.raises(CommandError) as info:
            seo_check(*args)
        assert info.value.returncode == 2

    def test_usage_error_from_the_command_line_exits_2(self):
        result = subprocess.run(
            [sys.executable, "-m", "django", "seo_check", "--mode", "nope"],
            capture_output=True, text=True, env={**os.environ, "DJANGO_SETTINGS_MODULE": "tests.settings_test"},
        )  # fmt: skip
        assert result.returncode == 2

    def test_rules_setting_changes_severity_and_turns_rules_off(self):
        with check_settings(CHECKS={"RULES": {"title": "warning", "description": "off"}}):
            pages(sitemap={"/none/": Spec(title="", description="")})
            found = findings()
        assert {f["rule"]: f["severity"] for f in found} == {"title.missing": "warning"}

    def test_select_a_group(self, site):
        pages(sitemap={"/none/": Spec(title="", description="")})
        assert {f["rule"] for f in findings("--select", "title")} == {"title.missing"}

    def test_text_report_groups_by_rule_and_pattern(self, site):
        pages(sitemap={f"/p{n}/": Spec(title="") for n in range(4)})
        _code, _found, out, _err = seo_check("--source", "sitemaps", "--format", "text", "--max-examples", "2")
        assert "ERROR   title.missing  4" in out and "fix: " in out
        assert out.count("https://www.example.com/p") == 2  # two examples for the one pattern

    def test_site_wide_line(self, site):
        pages(sitemap={f"/p{n}/": Spec(title="") for n in range(25)})
        _code, _found, out, _err = seo_check("--source", "sitemaps", "--format", "text")
        assert "site-wide: 25 of 25 URLs" in out

    def test_csv_output_is_formula_safe(self, site, tmp_path):
        rule_registry.register(Formula())
        try:
            pages(sitemap={"/a/": Spec()})
            out = tmp_path / "f.csv"
            seo_check("--source", "sitemaps", "--format", "csv", "--output", str(out))
        finally:
            rule_registry.unregister("testext.formula")
        text = out.read_text(encoding="utf-8")
        assert text.startswith("rule,severity,url,path,pattern,message,detail")
        assert "'=HYPERLINK" in text and ",=HYPERLINK" not in text

    def test_hidden_paths_are_redacted(self):
        secret = "a-very-long-and-secret-path-xyz"
        with check_settings(SITEMAP_HIDDEN={"secret_path": secret, "sections": ["pages"]}):
            pages(**{f"/{secret}/sitemap.xml": Spec(title="")})
            _code, found, _out, _err = seo_check("--url", f"/{secret}/sitemap.xml")
            assert found and all(secret not in json.dumps(f) for f in found)
            _code, found, _out, _err = seo_check("--url", f"/{secret}/sitemap.xml", "--show-hidden")
            assert any(secret in json.dumps(f) for f in found)

    def test_list_rules(self, site):
        _code, _found, out, _err = seo_check("--list-rules", "--format", "text")
        assert "title.missing" in out and "hreflang.no_return" in out


# ======================================================================================
# The registry and extension rules
# ======================================================================================
class Raising(Rule):
    id = "testext.raising"
    severity = "warning"

    def check_page(self, page, run):
        raise RuntimeError("broken rule")


class Formula(Rule):
    id = "testext.formula"
    severity = "info"

    def check_page(self, page, run):
        yield Finding(self.id, page.url, '=HYPERLINK("http://evil.example")')


class OgImage(Rule):
    id = "testext.og_image"
    severity = "info"
    modes = frozenset({"render"})

    def check_page(self, page, run):
        if page.head is not None and "og:image" not in page.head.og:
            yield Finding(self.id, page.url, "no og:image")


@pytest.mark.django_db
class TestRegistry:
    def test_a_raising_rule_is_reported_once_and_the_run_continues(self, site, caplog):
        rule_registry.register(Raising())
        try:
            pages(sitemap={"/a/": Spec(title=""), "/b/": Spec(title="")})
            with caplog.at_level(logging.ERROR, logger="seo_suite"):
                found = findings()
        finally:
            rule_registry.unregister("testext.raising")
        failed = [f for f in found if f["rule"] == "internal.rule_failed"]
        assert len(failed) == 1 and failed[0]["detail"] == {"rule": "testext.raising"}
        assert len([f for f in found if f["rule"] == "title.missing"]) == 2
        assert "broken rule" in caplog.text

    def test_extension_rule_runs_in_its_modes(self, site):
        rule_registry.register(OgImage())
        try:
            pages(sitemap={"/a/": Spec()})
            assert urls(findings(rule="testext.og_image")) == {"/a/"}
            assert findings("--mode", "resolve", rule="testext.og_image") == []
        finally:
            rule_registry.unregister("testext.og_image")

    def test_an_extension_can_replace_a_core_rule(self, site):
        original = rule_registry.get("title.missing")

        class Quiet(Rule):
            id = "title.missing"
            severity = "info"

        rule_registry.register(Quiet())
        try:
            pages(sitemap={"/none/": Spec(title="")})
            assert findings(rule="title.missing") == []
        finally:
            rule_registry.register(original)

    @pytest.mark.parametrize(
        "attrs",
        [
            {"id": "Bad Id"},
            {"id": "nodot"},
            {"id": "a.b", "severity": "fatal"},
            {"id": "a.b", "modes": frozenset({"x"})},
        ],
    )
    def test_invalid_rules_are_refused(self, attrs):
        rule = type("R", (Rule,), attrs)()
        with pytest.raises(ValueError):
            rule_registry.register(rule)

    def test_finding_severity_is_checked(self):
        with pytest.raises(ValueError):
            Finding("a.b", None, "x", "fatal")

    def test_public_names(self):
        from seo_suite import extension

        for name in ("Rule", "Finding", "Page", "rule_registry"):
            assert name in extension.__all__ and getattr(extension, name) is not None


class Links(Rule):
    """Opt-in, two finding ids, and a path inside the page (the shape of a link checker)."""

    id = "testext.links"
    emits = frozenset({"testext.links_broken", "testext.links_redirect"})
    default_enabled = False

    def check_page(self, page, run):
        yield Finding("testext.links_broken", page.url, "broken", "error", path="/gone/")
        yield Finding("testext.links_redirect", page.url, "redirect", "info", path="/moved/")


class Foreign(Rule):
    id = "testext.foreign"

    def check_page(self, page, run):
        yield Finding("title.missing", page.url, "not mine")


class Writes(Rule):
    id = "testext.writes"

    def check_page(self, page, run):
        assert run.target("/b/").status == 200  # a target lookup renders (and rolls back) as usual
        ProbeTick.objects.create(ticks=4)
        return ()


class ManySiteWide(Rule):
    id = "testext.many"
    severity = "info"

    def finish(self, run):
        for n in range(25):
            yield Finding(self.id, f"https://{HOST}/n{n}/", f"site-wide {n}")


@pytest.fixture
def registered():
    added = []

    def register(rule):
        rule_registry.register(rule)
        added.append(rule.id)

    yield register
    for rule_id in added:
        rule_registry.unregister(rule_id)


@pytest.mark.django_db
class TestRegistryApi:
    def test_an_opt_in_rule_runs_only_when_selected(self, site, registered):
        registered(Links())
        pages(sitemap={"/a/": Spec()})
        assert [f for f in findings() if f["rule"].startswith("testext")] == []
        found = findings("--select", "testext.links_broken")
        assert [(f["rule"], f["path"]) for f in found] == [("testext.links_broken", "/gone/")]

    def test_each_emitted_id_is_known_and_can_be_turned_off(self, registered):
        registered(Links())
        assert rule_registry.known("testext.links_redirect") and "testext.links_redirect" in rule_registry.finding_ids()
        with check_settings(CHECKS={"RULES": {"testext.links_redirect": "off"}}):
            assert settings_warnings() == []
            pages(sitemap={"/a/": Spec()})
            found = findings("--select", "testext")
        assert {f["rule"] for f in found} == {"testext.links_broken"}

    def test_a_foreign_finding_id_is_a_rule_failure(self, site, registered):
        registered(Foreign())
        pages(sitemap={"/a/": Spec()})
        found = findings()
        assert [f["detail"] for f in found if f["rule"] == "internal.rule_failed"] == [{"rule": "testext.foreign"}]
        assert not [f for f in found if f["message"] == "not mine"]

    def test_a_rule_that_writes_is_refused(self, site, registered):
        registered(Writes())
        pages(sitemap={"/a/": Spec(), "/b/": Spec()})
        found = [f for f in findings() if f["rule"] == "internal.write_refused"]
        assert len(found) == 1 and found[0]["detail"]["rule"] == "testext.writes"
        assert found[0]["severity"] == "error" and ProbeTick.objects.count() == 0

    def test_finish_commits_in_slices(self, site, registered, monkeypatch, tmp_path):
        from seo_suite.checking import run as run_module

        monkeypatch.setattr(run_module, "FINISH_SLICE", 10)
        commits = []
        real = CheckWorkFile.commit
        monkeypatch.setattr(CheckWorkFile, "commit", lambda self, *a, **k: commits.append(1) or real(self, *a, **k))
        registered(ManySiteWide())
        pages(sitemap={"/a/": Spec()})
        found = findings(rule="testext.many")
        assert len(found) == 25 and len(commits) >= 4  # one batch, two slices, the last commit

    def test_an_interrupted_finish_is_redone_without_duplicates(self, site, registered, tmp_path):
        class Crashes(Rule):
            id = "testext.crash"
            crash = True

            def finish(self, run):
                yield Finding(self.id, None, "first")
                if Crashes.crash:
                    raise KeyboardInterrupt

        registered(Crashes())
        pages(sitemap={"/a/": Spec(title="")})
        out, state = tmp_path / "f.jsonl", tmp_path / "s.sqlite3"
        args = ("--source", "sitemaps", "--state", str(state), "--output", str(out))
        with pytest.raises(KeyboardInterrupt):
            seo_check(*args)
        Crashes.crash = False
        seo_check(*args)
        rules = [json.loads(line)["rule"] for line in out.read_text(encoding="utf-8").splitlines()]
        assert sorted(rules) == ["testext.crash", "title.missing"]

    def test_internal_ids_are_reserved(self):
        rule = type("R", (Rule,), {"id": "internal.mine"})()
        with pytest.raises(ValueError, match="reserved"):
            rule_registry.register(rule)

    def test_finding_ids_are_checked(self):
        with pytest.raises(ValueError):
            Finding("Not An Id", None, "x")

    def test_recall_tells_none_from_missing(self, site, registered):
        seen = {}

        class Remembers(Rule):
            id = "testext.remembers"

            def check_page(self, page, run):
                seen["before"] = run.recall(self.id, "k", "missing")
                run.remember(self.id, "k", None)
                seen["after"] = run.recall(self.id, "k", "missing")
                with pytest.raises(ValueError):
                    run.remember(self.id, "big", "x" * 70_000)
                return ()

        registered(Remembers())
        pages(sitemap={"/a/": Spec()})
        findings()
        assert seen == {"before": "missing", "after": None}

    def test_lazy_public_names(self):
        import seo_suite.checking as checking

        assert checking.CheckRun.__name__ == "CheckRun" and checking.TargetFacts.__name__ == "TargetFacts"
        assert checking.DuplicateGroup.__name__ == "DuplicateGroup"


@pytest.mark.django_db
class TestReviewRegressions:
    """Bugs found in review: each stays fixed."""

    def test_select_does_not_hide_a_broken_rule(self, site, registered):
        registered(Raising())
        pages(sitemap={"/a/": Spec()})
        code, found, _out, _err = seo_check("--source", "sitemaps", "--select", "testext")
        assert code == 1 and [f["rule"] for f in found] == ["internal.rule_failed"]

    def test_containment_lost_in_a_target_lookup_stops_the_run(self, site, monkeypatch):
        from seo_suite.adoption.fetch import ContainmentLost
        from seo_suite.checking.evaluate import RenderEvaluator

        def lost(self, target):
            raise ContainmentLost("default")

        monkeypatch.setattr(RenderEvaluator, "lookup", lost)
        pages(sitemap={"/a/": Spec(canonical=f"https://{HOST}/other/")})
        with pytest.raises(CommandError, match="closed the database connection") as info:
            seo_check("--source", "sitemaps")
        assert info.value.returncode == 2

    def test_a_rule_that_catches_the_refusal_is_still_reported(self, site, registered):
        from seo_suite.sitemaps.inspection import ReadOnlyViolation

        class Sneaky(Rule):
            id = "testext.sneaky"

            def check_page(self, page, run):
                try:
                    ProbeTick.objects.create(ticks=5)
                except ReadOnlyViolation:
                    pass
                return ()

        registered(Sneaky())
        pages(sitemap={"/a/": Spec()})
        found = [f for f in findings() if f["rule"] == "internal.write_refused"]
        assert [f["detail"]["rule"] for f in found] == ["testext.sneaky"] and ProbeTick.objects.count() == 0

    def test_work_file_problems_exit_2(self, site, tmp_path):
        from seo_suite.adoption.workfile import WorkFile

        pages(sitemap={"/a/": Spec()})
        for state in (tmp_path / "missing-dir" / "s.sqlite3", tmp_path / "text.sqlite3", tmp_path / "snap.sqlite3"):
            if state.name == "text.sqlite3":
                state.write_text("not a database " * 100, encoding="utf-8")
            if state.name == "snap.sqlite3":
                WorkFile(state).close()
            with pytest.raises(CommandError) as info:
                seo_check("--source", "sitemaps", "--state", str(state))
            assert info.value.returncode == 2, state

    def test_a_raising_source_exits_2(self, site):
        with pytest.raises(CommandError, match="raised") as info:
            seo_check("--source", "tests.test_seo_check.broken_source")
        assert info.value.returncode == 2

    def test_stdin_cannot_be_resumed(self, site, tmp_path):
        with pytest.raises(CommandError, match="stdin") as info:
            seo_check("--urls-file", "-", "--state", str(tmp_path / "s.sqlite3"))
        assert info.value.returncode == 2

    def test_a_failed_commit_leaves_no_line_twice(self, site, monkeypatch, tmp_path):
        import sqlite3

        real = CheckWorkFile.commit
        calls = []

        def flaky(self, seqs, *args, **kwargs):
            calls.append(1)
            if len(calls) == 2:
                raise sqlite3.OperationalError("database is locked")
            return real(self, seqs, *args, **kwargs)

        monkeypatch.setattr(CheckWorkFile, "commit", flaky)
        pages(sitemap={f"/p{n}/": Spec(title="") for n in range(6)})
        out, state = tmp_path / "f.jsonl", tmp_path / "s.sqlite3"
        args = ("--source", "sitemaps", "--state", str(state), "--output", str(out), "--select", "title.missing")
        seo_check(*args, "--limit", "2")  # the first batch commits
        with pytest.raises(CommandError, match="locked") as info:
            seo_check(*args, "--limit", "2")  # the second batch's commit fails after its lines were written
        assert info.value.returncode == 2
        seo_check(*args)
        urls_out = [json.loads(line)["url"] for line in out.read_text(encoding="utf-8").splitlines()]
        assert sorted(urls_out) == sorted(set(urls_out)) and len(urls_out) == 6

    def test_canonicals_naming_production_match_on_another_host(self, site):
        pages(sitemap={"/a/": Spec(), "/b/": Spec()})  # canonicals name https://www.example.com
        _code, found, _out, _err = seo_check("--source", "sitemaps", "--host", "alt.example.com")
        assert not [f for f in found if f["rule"].startswith(("canonical.", "sitemap."))]

    def test_a_site_domain_that_is_not_canonical_is_reported(self, site, monkeypatch):
        from django.apps import apps

        if not apps.is_installed("django.contrib.sites"):
            pytest.skip("needs django.contrib.sites")

        monkeypatch.setitem(SITE_DOMAIN, "domain", "old.example.com")
        pages(sitemap={"/a/": Spec()})
        found = findings(rule="sitemap.url_not_canonical_host")
        assert [f["detail"]["host"] for f in found] == ["old.example.com"]

    def test_a_target_without_html_is_not_reported_for_hreflang(self, site):
        pages(
            sitemap={
                "/en/": Spec(hreflang=(("en", f"https://{HOST}/en/"), ("de", f"https://{HOST}/de.pdf"))),
                "/de.pdf": Spec(raw="%PDF", content_type="application/pdf"),
            }
        )
        assert findings(rule="hreflang.no_return") == []


def broken_source():
    raise RuntimeError("source broke")


def test_jsonld_blocks_keep_their_text_and_why_they_failed():
    from seo_suite.htmlpage import MAX_JSONLD_CHARS, jsonld_block

    good = jsonld_block('{"@type": "Thing"}')
    assert good.valid and good.text == '{"@type": "Thing"}' and good.error is None
    bad = jsonld_block('{"@type": ')
    assert not bad.valid and bad.error.startswith("invalid_json") and bad.text == '{"@type": '
    big = jsonld_block("[" + "1," * MAX_JSONLD_CHARS + "1]")
    assert big.error == "too_large" and big.text == ""


@pytest.mark.django_db
def test_resolve_mode_jsonld_is_what_the_template_writes(site):
    from seo_suite.checking.evaluate import head_from_data

    head = head_from_data({"jsonld": [{"@type": "Thing", "name": "</script>"}]})
    assert "</script>" not in head.jsonld[0].text and head.jsonld[0].types == ("Thing",)


# ======================================================================================
# Settings and system checks
# ======================================================================================
class TestSettings:
    def test_defaults_are_clean(self):
        assert settings_errors() == [] and settings_warnings() == []

    @pytest.mark.parametrize(
        ("value", "text"),
        [
            ({"URL_SOURCES": "sitemaps"}, "URL_SOURCES must be a list"),
            ({"URL_SOURCES": ["nope"]}, "unknown source"),
            ({"URL_SOURCES": ["no.such.callable"]}, "cannot be imported"),
            ({"TITLE_LENGTH": (60, 10)}, "TITLE_LENGTH"),
            ({"DESCRIPTION_LENGTH": "short"}, "DESCRIPTION_LENGTH"),
            ({"MAX_PAGE_BYTES": 0}, "MAX_PAGE_BYTES"),
            ({"RULES": []}, "RULES must be a dict"),
        ],
    )
    def test_e050(self, value, text):
        from seo_suite.checking.checks import check_seo_check_settings

        with check_settings(CHECKS=value):
            messages = check_seo_check_settings()
        assert any(m.id == "seo_suite.E050" and text in m.msg for m in messages)

    @pytest.mark.parametrize(
        ("value", "text"),
        [
            ({"RULE": {}}, "unknown key"),
            ({"RULES": {"titel": "off"}}, "names no registered rule"),
            ({"RULES": {"title": "fatal"}}, "use 'error'"),
        ],
    )
    def test_w050(self, value, text):
        from seo_suite.checking.checks import check_seo_check_settings

        with check_settings(CHECKS=value):
            messages = check_seo_check_settings()
        assert any(m.id == "seo_suite.W050" and text in m.msg for m in messages)

    def test_w004_knows_checks(self):
        from seo_suite.checks import check_unknown_settings

        with check_settings(CHECKS={"RULES": {"title": "off"}}):
            assert check_unknown_settings() == []

    @pytest.mark.django_db
    def test_a_bad_setting_refuses_the_run(self):
        with check_settings(CHECKS={"MAX_PAGE_BYTES": -1}):
            with pytest.raises(CommandError, match="not usable") as info:
                seo_check()
        assert info.value.returncode == 2

    def test_severity_for_longest_prefix(self):
        settings = CheckSettings({"RULES": {"title": "info", "title.missing": "warning"}})
        assert settings.severity_for("title.missing", "error") == "warning"
        assert settings.severity_for("title.length", "info") == "info"
        assert settings.severity_for("titles.x", "error") == "error"


# ======================================================================================
# Scale: duplicates of 20k pages in flat memory; install changes nothing
# ======================================================================================
@pytest.mark.django_db
def test_duplicate_detection_memory_is_bounded(tmp_path):
    from seo_suite.checking.rules.meta import TitleDuplicate
    from seo_suite.checking.run import CheckOptions, CheckRun, _Runner
    from seo_suite.htmlpage import PageData

    runner = _Runner(CheckOptions(), io.StringIO(), lambda m: None)
    runner.work = CheckWorkFile(tmp_path / "w.sqlite3")
    runner.work.acquire(600)
    run = CheckRun(runner)
    rule = TitleDuplicate()
    tracemalloc.start()
    try:
        for start in range(0, 20_000, 500):
            for n in range(start, start + 500):
                head = PageData(titles=[f"Title {n % 9_000}"], canonicals=[f"https://{HOST}/p{n}/"])
                page = Page(url=f"https://{HOST}/p{n}/", path=f"/p{n}/", mode="render", status=200, head=head)
                list(rule.check_page(page, run))
            runner.work.commit([], runner.pending, 0)
            runner.pending = type(runner.pending)()
        found = sum(1 for _ in rule.finish(run))
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
        runner.work.close()
    assert found == 20_000  # every title is shared by two or three pages
    assert peak < 4_000_000


def test_requests_never_load_the_check_rules(tmp_path):
    """Installing the package changes nothing: a request does not even import the rules."""
    script = (
        "import django, sys\n"
        "django.setup()\n"
        "from django.test import Client\n"
        "from django.test.utils import setup_test_environment\n"
        "setup_test_environment()\n"
        "from django.test.utils import override_settings\n"
        "with override_settings(ALLOWED_HOSTS=['testserver'], ROOT_URLCONF='tests.adoption_urls'):\n"
        "    Client().get('/robots.txt')\n"
        "print('seo_suite.checking.rules' in sys.modules, 'seo_suite.checking.run' in sys.modules)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True,
        env={**os.environ, "DJANGO_SETTINGS_MODULE": "tests.settings_test"},
    )  # fmt: skip
    assert result.stdout.strip().splitlines()[-1] == "False False", result.stderr
