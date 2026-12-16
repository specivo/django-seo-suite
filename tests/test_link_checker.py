"""seo_check --links: extraction, internal targets, the SSRF guard, politeness, reports, chunked runs.

External checks run against a local stub server only. The guard refuses loopback, so the
tests let 127.0.0.1 through with the checker's private ``_allow`` argument and give test
host names their addresses with a fake resolver: nothing here reaches the network.
"""

from __future__ import annotations

import csv
import io
import json
import socket
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from django.conf import settings
from django.test import override_settings

from seo_suite.checking.external import ExternalChecker, ExternalOptions, crawl_delay, host_allowed
from seo_suite.checking.linkparse import extract_links, normalise_target, srcset_urls
from seo_suite.checking.netguard import AddressGuard, Client, address_problem
from tests.check_urls import HOST, PAGES, ROBOTS, Spec
from tests.test_seo_check import check_settings, pages, reset, seo_check  # noqa: F401 - reset is autouse

COMMON = "django.middleware.common.CommonMiddleware"


@contextmanager
def link_site(**seo):
    middleware = [*settings.MIDDLEWARE, COMMON]
    with check_settings(**seo), override_settings(ROOT_URLCONF="tests.link_urls", MIDDLEWARE=middleware):
        yield


@pytest.fixture
def site():
    with link_site():
        yield


def run_links(*sources, extra=()):
    args = [arg for path in sources for arg in ("--url", path)]
    return seo_check("--links", *args, *extra)


def links(*sources, rule=None, extra=()):
    _code, found, _out, _err = run_links(*sources, extra=extra)
    return [f for f in found if f["rule"].startswith("links.") and (rule is None or f["rule"] == rule)]


def page_with(*hrefs, **spec) -> Spec:
    body = "".join(f'<a href="{href}">x</a>' for href in hrefs)
    return Spec(body=body, **spec)


def target(finding) -> str:
    return finding["path"].replace(f"https://{HOST}", "")


# ======================================================================================
# Extraction
# ======================================================================================
class TestExtraction:
    def test_base_href_applies_to_links_before_it(self):
        html = '<a href="b/">1</a><head><base href="https://cdn.example.org/x/"></head><a href="c">2</a>'
        assert [link.url for link in extract_links(html, "https://www.example.com/p/")] == [
            "https://cdn.example.org/x/b/", "https://cdn.example.org/x/c",
        ]  # fmt: skip

    def test_srcset_with_descriptors(self):
        assert srcset_urls("a.jpg 1x, b.jpg 2x") == ["a.jpg", "b.jpg"]
        assert srcset_urls("a,b.jpg 640w,c.jpg  1280w") == ["a,b.jpg", "c.jpg"]
        assert srcset_urls("img.jpg") == ["img.jpg"]
        assert srcset_urls("a.jpg (x, y) 1x, b.jpg") == ["a.jpg", "b.jpg"]
        html = '<img src="/i.jpg" srcset="/s.jpg 1x, /m.jpg 2x"><picture><source srcset="/w.webp 640w"></picture>'
        found = [(link.url, link.tag) for link in extract_links(html, "https://h.example/")]
        assert found == [("https://h.example/i.jpg", "img"), ("https://h.example/s.jpg", "srcset"),
                         ("https://h.example/m.jpg", "srcset"), ("https://h.example/w.webp", "srcset")]  # fmt: skip

    def test_unquoted_attributes_and_entities(self):
        html = "<a href=/a/?x=1&amp;y=2>1</a><a href='/b/?q=&quot;'>2</a><A HREF=/c/>3</A>"
        assert [link.url for link in extract_links(html, "https://h.example/")] == [
            "https://h.example/a/?x=1&y=2", 'https://h.example/b/?q="', "https://h.example/c/",
        ]  # fmt: skip

    def test_links_inside_script_and_style_are_ignored(self):
        html = '<script>var s = "<a href=\'/in-script/\'>";</script><style>a[href="/in-style/"]{}</style><a href="/x/">'
        assert [link.url for link in extract_links(html, "https://h.example/")] == ["https://h.example/x/"]

    def test_skipped_schemes_fragments_and_bad_urls(self):
        html = ('<a href="mailto:a@b.c">m</a><a href="tel:1">t</a><a href="javascript:void(0)">j</a>'
                '<a href="data:text/plain,x">d</a><a href="#top">f</a><a href="http://[bad/">b</a>'
                '<a href="/p/#frag">p</a><a href="ftp://h/f">ftp</a><a>no href</a>')  # fmt: skip
        assert [link.url for link in extract_links(html, "https://h.example/")] == ["https://h.example/p/"]

    def test_normalised_form(self):
        assert normalise_target("HTTPS://WWW.Example.COM:443/a?b#c", "https://x/") == "https://www.example.com/a?b"
        assert normalise_target("http://h.example:8080", "https://x/") == "http://h.example:8080/"
        assert normalise_target("/a\n/b\t", "https://h.example/") == "https://h.example/a/b"

    def test_area_and_canonical(self):
        html = '<link rel="canonical" href="/c/"><map><area href="/area/"></map>'
        assert [(link.url, link.tag) for link in extract_links(html, "https://h.example/")] == [
            ("https://h.example/area/", "area")
        ]


# ======================================================================================
# Internal targets (render mode)
# ======================================================================================
@pytest.mark.django_db
class TestInternal:
    def test_link_to_a_missing_object_reports_links_broken(self, site):
        pages(**{"/a/": page_with("/missing/", "/ok/"), "/ok/": Spec()})
        found = links("/a/", rule="links.broken")
        assert [(f["url"], target(f), f["severity"]) for f in found] == [
            (f"https://{HOST}/a/", "/missing/", "error")
        ]
        assert found[0]["detail"]["status"] == 404 and found[0]["detail"]["tag"] == "a"

    def test_other_4xx(self, site):
        pages(**{"/a/": page_with("/bad/", "/login/"), "/bad/": Spec(status=400), "/login/": Spec(status=403)})
        found = links("/a/")
        assert {(f["rule"], target(f), f["severity"]) for f in found} == {
            ("links.broken", "/bad/", "warning"), ("links.unverified", "/login/", "info"),
        }  # fmt: skip

    def test_server_error(self, site):
        pages(**{"/a/": page_with("/boom/"), "/boom/": Spec()})
        assert [target(f) for f in links("/a/", rule="links.server_error")] == ["/boom/"]

    def test_link_to_an_append_slash_path_reports_links_redirect(self, site):
        pages(**{"/a/": page_with("/noslash"), "/noslash/": Spec()})
        found = links("/a/")
        assert [(f["rule"], target(f), f["detail"]["final"]) for f in found] == [
            ("links.redirect", "/noslash", f"https://{HOST}/noslash/")
        ]

    def test_temporary_redirect_is_info(self, site):
        pages(**{"/a/": page_with("/tmp/"), "/tmp/": Spec(status=302, headers={"Location": "/ok/"}), "/ok/": Spec()})
        assert [f["severity"] for f in links("/a/", rule="links.redirect")] == ["info"]

    def test_two_hop_redirect_reports_a_chain(self, site):
        pages(**{
            "/a/": page_with("/r1/"), "/r1/": Spec(status=301, headers={"Location": "/r2/"}),
            "/r2/": Spec(status=301, headers={"Location": "/ok/"}), "/ok/": Spec(),
        })  # fmt: skip
        found = links("/a/")
        assert [(f["rule"], f["detail"]["hops"]) for f in found] == [
            ("links.redirect_chain", [f"https://{HOST}/r2/", f"https://{HOST}/ok/"])
        ]

    def test_loop_reported(self, site):
        pages(**{
            "/a/": page_with("/l1/", "/far/"), "/l1/": Spec(status=301, headers={"Location": "/l2/"}),
            "/l2/": Spec(status=301, headers={"Location": "/l1/"}),
            **{f"/far/{'x/' * n}": Spec(status=301, headers={"Location": f"/far/{'x/' * (n + 1)}"}) for n in range(8)},
        })  # fmt: skip
        PAGES["/far/"] = Spec(status=301, headers={"Location": "/far/x/"})
        found = links("/a/", rule="links.redirect_loop")
        assert sorted(target(f) for f in found) == ["/far/", "/l1/"]

    def test_redirect_off_site(self, site):
        pages(**{"/a/": page_with("/go/"), "/go/": Spec(status=302, headers={"Location": "https://partner.example/"})})
        assert [target(f) for f in links("/a/", rule="links.redirect_offsite")] == ["/go/"]

    def test_noindex_and_disallowed_targets(self, site):
        ROBOTS.update(text="User-agent: *\nDisallow: /private/\n")
        pages(**{"/a/": page_with("/hidden/", "/private/x/"), "/hidden/": Spec(robots="noindex"),
                 "/private/x/": Spec()})  # fmt: skip
        assert {(f["rule"], target(f)) for f in links("/a/")} == {
            ("links.to_noindex", "/hidden/"), ("links.to_disallowed", "/private/x/"),
        }  # fmt: skip

    def test_insecure_link_to_own_host_is_not_also_a_redirect(self, site, monkeypatch):
        pages(**{"/a/": page_with(f"http://{HOST}/ok/"), "/ok/": Spec()})
        found = links("/a/")
        assert [(f["rule"], f["severity"]) for f in found] == [("links.insecure", "warning")]

    def test_missing_static_file_reported(self, tmp_path):
        static = tmp_path / "static"
        static.mkdir()
        (static / "app.css").write_text("body{}")
        pages(**{"/a/": page_with("/static/app.css", "/static/missing.css", "/static/app.css?v=2")})
        with link_site(), override_settings(STATIC_URL="/static/", STATIC_ROOT=str(static)):
            found = links("/a/")
            # No STATIC_ROOT and no staticfiles finders: nothing can be told, nothing is reported.
            with override_settings(STATIC_ROOT=None):
                assert links("/a/") == []
        assert [(f["rule"], target(f), f["detail"]["static"]) for f in found] == [
            ("links.broken", "/static/missing.css", "missing.css")
        ]

    def test_media_is_checked_only_when_asked(self, tmp_path):
        (tmp_path / "there.jpg").write_bytes(b"x")
        pages(**{"/a/": Spec(body='<img src="/media/there.jpg"><img src="/media/gone.jpg">')})
        with link_site(), override_settings(MEDIA_URL="/media/", MEDIA_ROOT=str(tmp_path)):
            _code, found, _out, err = run_links("/a/")
            assert not [f for f in found if f["rule"].startswith("links.")]
            assert "2 media link targets not checked (add --media)" in err
            found = links("/a/", extra=("--media",))
        assert [(f["rule"], target(f), f["severity"]) for f in found] == [
            ("links.broken", "/media/gone.jpg", "error")
        ]

    def test_link_to_another_allowed_host_is_external(self, site):
        """``alt.example.com`` is in ``ALLOWED_HOSTS`` but may be another site: never rendered here."""
        pages(**{"/a/": page_with("https://alt.example.com/missing/")})
        _code, found, _out, err = run_links("/a/")
        assert not [f for f in found if f["rule"].startswith("links.")]
        assert "1 external link targets not checked (add --external)" in err

    def test_srcset_candidate_is_a_warning(self, site):
        pages(**{"/a/": Spec(body='<img src="/gone.jpg" srcset="/gone2.jpg 2x">')})
        assert sorted((target(f), f["severity"]) for f in links("/a/", rule="links.broken")) == [
            ("/gone.jpg", "error"), ("/gone2.jpg", "warning"),
        ]  # fmt: skip

    def test_each_unique_target_rendered_once(self, site, monkeypatch):
        from seo_suite.adoption.fetch import InProcessFetcher

        asked = []
        real = InProcessFetcher.fetch_response
        monkeypatch.setattr(InProcessFetcher, "fetch_response", lambda self, t: asked.append(t) or real(self, t))
        sources = [f"/p{n}/" for n in range(5)]
        pages(**{path: page_with("/shared/", "/gone/", "/p0/") for path in sources}, **{"/shared/": Spec()})
        found = links(*sources)
        assert asked.count("/shared/") == 1 and asked.count("/gone/") == 1
        assert asked.count("/p0/") == 1  # evaluated as a page: its link target costs nothing more
        assert len([f for f in found if f["rule"] == "links.broken"]) == 5

    def test_link_matching_a_redirect_rule_reports_the_rules_target(self, site):
        from django.apps import apps

        if not apps.is_installed("seo_suite.contrib.redirects"):
            pytest.skip("needs seo_suite.contrib.redirects")
        from seo_suite.contrib.redirects.models import Redirect

        rule = Redirect.objects.create(source="/old/", target="/new/")
        pages(**{"/a/": page_with("/old/"), "/new/": Spec()})
        found = links("/a/")
        assert [(f["rule"], f["detail"]["final"], f["detail"]["redirect_rule"]) for f in found] == [
            ("links.redirect", f"https://{HOST}/new/", rule.pk)
        ]

    def test_broken_link_targets_are_not_logged_as_404s(self):
        from django.apps import apps

        if not apps.is_installed("seo_suite.contrib.redirects"):
            pytest.skip("needs seo_suite.contrib.redirects")
        from seo_suite.contrib.redirects.models import NotFoundPath

        pages(**{"/a/": page_with("/nowhere/")})
        with link_site(NOT_FOUND_LOG=True):
            assert links("/a/", rule="links.broken")
        assert NotFoundPath.objects.count() == 0


# ======================================================================================
# Read-only, opt-in, exit codes, output
# ======================================================================================
@pytest.mark.django_db
class TestRunner:
    def test_off_by_default(self, site, tmp_path):
        """Install changes nothing: without --links no link rule runs and no link is stored."""
        pages(**{"/a/": page_with("/missing/")})
        state = tmp_path / "state.sqlite3"
        _code, found, _out, _err = seo_check("--url", "/a/", "--state", str(state))
        assert not [f for f in found if f["rule"].startswith("links.")]
        import sqlite3

        db = sqlite3.connect(state)
        assert db.execute("SELECT COUNT(*) FROM links").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM link_targets").fetchone()[0] == 0
        db.close()

    def test_list_rules_marks_them_opt_in(self, site):
        from seo_suite.checking import rule_registry

        rules = [rule for rule in rule_registry.all() if rule.id.startswith("links.")]
        assert len(rules) == 13 and not any(rule.default_enabled for rule in rules)

    def test_linked_view_that_writes_leaves_no_row(self, site):
        from tests.testapp.models import ProbeTick

        pages(**{"/a/": page_with("/writes/"), "/writes/": Spec()})
        links("/a/")
        assert ProbeTick.objects.count() == 0

    def test_link_phase_runs_under_the_write_guard(self, site, monkeypatch):
        from seo_suite.checking import linkphase
        from tests.testapp.models import ProbeTick

        def writes(name, kind):
            ProbeTick.objects.create(ticks=3)
            return True

        monkeypatch.setattr(linkphase, "_file_exists", writes)
        pages(**{"/a/": page_with("/static/x.css")})
        with override_settings(STATIC_URL="/static/"):
            found = links("/a/")
        assert ProbeTick.objects.count() == 0
        assert found == []  # the refused write is a failed lookup, never a broken link

    def test_resolve_mode_is_refused(self, site):
        from django.core.management.base import CommandError

        with pytest.raises(CommandError, match="--links needs rendered pages"):
            seo_check("--links", "--mode", "resolve", "--url", "/a/")
        with pytest.raises(CommandError, match="need --links"):
            seo_check("--external", "--url", "/a/")

    def test_exit_codes(self, site):
        pages(**{"/a/": page_with("/missing/"), "/b/": page_with("/hidden/"), "/hidden/": Spec(robots="noindex")})
        assert run_links("/a/")[0] == 1
        assert run_links("/b/")[0] == 0
        assert run_links("/b/", extra=("--fail-on", "info"))[0] == 1

    def test_select_with_links_keeps_other_rules(self, site):
        pages(**{"/a/": page_with("/missing/", title="")})
        _code, found, _out, _err = seo_check("--links", "--select", "title", "--url", "/a/")
        assert {f["rule"] for f in found} == {"title.missing", "links.broken"}

    def test_chunked_run_equals_single_run(self, site, tmp_path):
        sources = [f"/p{n}/" for n in range(6)]
        pages(**{path: page_with(f"/gone{n}/", "/r/", "/p0/") for n, path in enumerate(sources)},
              **{"/r/": Spec(status=301, headers={"Location": "/p1/"})})  # fmt: skip
        args = [arg for path in sources for arg in ("--url", path)]
        _code, single, _out, _err = seo_check("--links", *args)
        state, output = tmp_path / "s.sqlite3", tmp_path / "out.jsonl"
        for _run in range(20):
            _code, _found, out, _err = seo_check(
                "--links", *args, "--state", str(state), "--limit", "2", "--output", str(output)
            )
            if "run the same command again" not in out:
                break
        chunked = [json.loads(line) for line in output.read_text().splitlines()]

        def key(f):
            return (f["rule"], f["url"], f["path"])

        assert sorted(map(key, chunked)) == sorted(map(key, single))
        assert len([f for f in single if f["rule"] == "links.broken"]) == 6

    def test_select_narrows_the_link_rules(self, site):
        pages(**{"/a/": page_with("/missing/", "/r/"), "/r/": Spec(status=301, headers={"Location": "/a/"})})
        _code, found, _out, _err = seo_check("--links", "--select", "links.broken", "--url", "/a/")
        assert {f["rule"] for f in found} == {"links.broken"}

    def test_ignore_and_rules_off_turn_link_rules_off(self, site):
        pages(**{"/a/": page_with("/missing/", "/r/"), "/r/": Spec(status=301, headers={"Location": "/a/"})})
        _code, found, _out, _err = seo_check("--links", "--ignore", "links.redirect", "--url", "/a/")
        assert "links.redirect" not in {f["rule"] for f in found} and "links.broken" in {f["rule"] for f in found}
        with link_site(CHECKS={"RULES": {"links.broken": "off"}}):
            found = links("/a/")
        assert "links.broken" not in {f["rule"] for f in found} and "links.redirect" in {f["rule"] for f in found}

    def test_a_page_whose_links_cannot_be_read_does_not_stop_the_run(self, site, monkeypatch):
        from seo_suite.checking import linkphase

        real = linkphase.extract_links

        def extract(html, url):
            if url.endswith("/bad/"):
                raise ValueError("unreadable")
            return real(html, url)

        monkeypatch.setattr(linkphase, "extract_links", extract)
        pages(**{"/bad/": page_with("/missing/"), "/a/": page_with("/gone/")})
        code, found, _out, _err = run_links("/bad/", "/a/")
        assert code == 1 and [target(f) for f in found if f["rule"] == "links.broken"] == ["/gone/"]

    def test_interrupted_link_phase_resumes_with_the_same_findings(self, site, tmp_path, monkeypatch):
        from seo_suite.checking import linkphase
        from seo_suite.checking.run import _Runner

        sources = [f"/p{n}/" for n in range(4)]
        pages(**{path: page_with(*[f"/gone{n}-{k}/" for k in range(5)], "/r/") for n, path in enumerate(sources)},
              **{"/r/": Spec(status=301, headers={"Location": "/p1/"})})  # fmt: skip
        args = [arg for path in sources for arg in ("--url", path)]
        _code, single, _out, _err = seo_check("--links", *args)
        monkeypatch.setattr(linkphase, "COMMIT_EVERY", 3)
        calls = [0]

        def out_of_time(self):
            calls[0] += 1
            return calls[0] % 7 == 0  # stops the page and the link phase every few targets

        monkeypatch.setattr(_Runner, "out_of_time", out_of_time)
        state, output = tmp_path / "s.sqlite3", tmp_path / "out.jsonl"
        runs = 0
        while runs < 40:
            runs += 1
            _code, _found, out, _err = seo_check("--links", *args, "--state", str(state), "--output", str(output))
            if "run the same command again" not in out:
                break
        chunked = [json.loads(line) for line in output.read_text().splitlines()]

        def key(f):
            return (f["rule"], f["url"], f["path"])

        assert runs > 2
        assert sorted(map(key, chunked)) == sorted(map(key, single))

    def test_text_report_groups_by_target_and_source_pattern(self, site):
        sources = [f"/blog/{n}/" for n in range(4)]
        pages(**{path: page_with("/old/") for path in sources}, **{"/x/": page_with("/old/", "/gone/")})
        _code, _found, out, _err = seo_check("--links", "--format", "text", *[a for p in [*sources, "/x/"]
                                                                                for a in ("--url", p)])  # fmt: skip
        section = out.split("links.broken", 1)[1]
        assert "by target" in section and "by source pattern" in section
        assert f"https://{HOST}/old/  5 links" in section
        assert section.index("/old/") < section.index("/gone/")

    def test_csv_cells_are_neutralised(self, site, tmp_path):
        pages(**{"/a/": page_with("/=HYPERLINK(1)/", "/-x/")})
        output = tmp_path / "f.csv"
        seo_check("--links", "--url", "/a/", "--format", "csv", "--output", str(output))
        rows = list(csv.reader(io.StringIO(output.read_text())))
        assert len(rows) == 3
        assert all(not cell.startswith(("=", "+", "-", "@", "\t", "\r")) for row in rows for cell in row)


# ======================================================================================
# The SSRF guard
# ======================================================================================
class TestAddresses:
    @pytest.mark.parametrize("address", [
        "127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.0.1", "169.254.169.254", "100.64.0.1", "0.0.0.0",
        "224.0.0.1", "240.0.0.1", "255.255.255.255", "::1", "::", "fe80::1", "fe80::1%eth0", "fc00::1", "ff02::1",
        "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::ffff:169.254.169.254", "::10.0.0.1", "64:ff9b::a00:1",
        "2002:a00:1::1", "2001:0:4136:e378:8000:63bf:f5ff:fffe", "::ffff:0:a00:1", "::ffff:0:808:808",
        "64:ff9b:1::a00:1", "100::1", "2001:db8::1",
    ])  # fmt: skip
    def test_refused(self, address):
        assert address_problem(address) is not None

    @pytest.mark.parametrize("address", ["8.8.8.8", "1.1.1.1", "2001:4860:4860::8888", "::ffff:8.8.8.8"])
    def test_public(self, address):
        assert address_problem(address) is None


class _Resolver:
    """Test host names to addresses (``getaddrinfo`` signature); unknown names fail like DNS."""

    def __init__(self, names):
        self.names = names
        self.asked = []

    def __call__(self, host, port, family=0, type=0, *rest):
        self.asked.append(host)
        if host not in self.names:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        result = []
        for address in self.names[host]:
            family = socket.AF_INET6 if ":" in address else socket.AF_INET
            sockaddr = (address, port, 0, 0) if family == socket.AF_INET6 else (address, port)
            result.append((family, socket.SOCK_STREAM, 6, "", sockaddr))
        return result


@pytest.fixture
def no_connect(monkeypatch):
    """Records every socket connect; only the local stub (127.0.0.1) is ever really connected to."""
    calls = []
    real = socket.socket.connect

    def connect(self, address):
        calls.append(address)
        if address[0] != "127.0.0.1":
            raise AssertionError(f"a test tried to connect to {address!r}")
        return real(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    return calls


class TestGuard:
    def client(self, names, **kwargs):
        return Client(AddressGuard(_resolver=_Resolver(names), **kwargs), "test-agent/1", timeout=2)

    @pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.8", "169.254.169.254", "::1", "fe80::2",
                                         "::ffff:127.0.0.1"])  # fmt: skip
    def test_public_name_resolving_to_a_private_address_is_refused_without_a_connection(self, address, no_connect):
        answer = self.client({"public.test": [address]}).request("http://public.test/", "HEAD")
        assert answer.refused == "private_address" and answer.status is None
        assert no_connect == []

    def test_one_private_address_among_public_ones_refuses_the_host(self, no_connect):
        answer = self.client({"mixed.test": ["8.8.8.8", "10.0.0.1"]}).request("http://mixed.test/", "HEAD")
        assert answer.refused == "private_address" and no_connect == []

    @pytest.mark.parametrize("url", [
        "http://127.0.0.1/", "http://[::1]/", "http://169.254.169.254/latest/", "http://10.0.0.1/",
        "http://[::ffff:127.0.0.1]/", "http://[fe80::1]/",
    ])  # fmt: skip
    def test_literal_addresses_are_refused_without_a_lookup(self, url, no_connect):
        answer = Client(AddressGuard(), "test-agent/1", timeout=2).request(url, "GET")
        assert answer.refused == "private_address"
        assert no_connect == []

    @pytest.mark.parametrize("host", ["2130706433", "0x7f.1", "017700000001", "127.1"])
    def test_numeric_host_forms_are_vetted_after_resolution(self, host, no_connect):
        """getaddrinfo turns these into 127.0.0.1 (inet_aton forms); the resolved address is what is vetted."""
        answer = self.client({host: ["127.0.0.1"]}).request(f"http://{host}/", "GET")
        assert answer.refused == "private_address" and no_connect == []

    @pytest.mark.parametrize(("url", "reason"), [
        ("ftp://public.test/", "scheme"), ("file:///etc/passwd", "scheme"), ("gopher://public.test/", "scheme"),
        ("http://public.test:8080/", "port"), ("https://public.test:22/", "port"),
        ("http://user:pw@public.test/", "credentials"), ("http:///nohost", "invalid"),
    ])  # fmt: skip
    def test_url_refusals(self, url, reason, no_connect):
        assert self.client({"public.test": ["8.8.8.8"]}).request(url, "HEAD").refused == reason
        assert no_connect == []

    def test_environment_proxy_is_ignored(self, monkeypatch, stub, no_connect):
        proxy = Stub()
        monkeypatch.setenv("HTTP_PROXY", proxy.url)
        monkeypatch.setenv("http_proxy", proxy.url)
        monkeypatch.setenv("HTTPS_PROXY", proxy.url)
        client = Client(AddressGuard(_allow=["127.0.0.1/32"], _resolver=_Resolver(
            {"public.test": ["127.0.0.1"], "evil.test": ["10.0.0.1"]})), "test-agent/1", 2,
            frozenset({stub.port}))  # fmt: skip
        assert client.request(f"http://evil.test:{stub.port}/", "GET").refused == "private_address"
        assert client.request(f"http://public.test:{stub.port}/ok", "GET").status == 200
        assert proxy.requests == [] and all(address[1] == stub.port for address in no_connect)
        proxy.close()

    def test_the_hook_is_used_on_this_python(self):
        import http.client

        assert "_create_connection" in http.client.HTTPConnection("h").__dict__


# ======================================================================================
# External checks against a local stub
# ======================================================================================
class Stub:
    """A threaded HTTP server on 127.0.0.1 answering by path; records requests per Host."""

    def __init__(self):
        self.requests: list[dict] = []
        self.inflight = 0
        self.max_inflight = 0
        self.robots = "User-agent: *\nDisallow: /blocked\nDisallow: /*.pdf$\n"
        self.lock = threading.Lock()
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_HEAD(self):
                stub.handle(self, head=True)

            def do_GET(self):
                stub.handle(self, head=False)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def handle(self, handler, head):
        with self.lock:
            self.inflight += 1
            self.max_inflight = max(self.max_inflight, self.inflight)
            self.requests.append({
                "method": handler.command, "path": handler.path, "time": time.monotonic(),
                "host": handler.headers.get("Host", ""), "headers": dict(handler.headers),
            })  # fmt: skip
        try:
            self.respond(handler, head)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            with self.lock:
                self.inflight -= 1

    def respond(self, handler, head):
        path = handler.path
        port = self.port
        routes = {
            "/robots.txt": (200, {}, self.robots) if self.robots is not None
            else (301, {"Location": f"http://other.test:{port}/robots.txt"}, ""),
            "/ok": (200, {"Set-Cookie": "session=1"}, "fine"),
            "/moved": (301, {"Location": f"http://public.test:{port}/ok"}, ""),
            "/temp": (302, {"Location": "/ok"}, ""),
            "/loop": (301, {"Location": "/loop2"}, ""), "/loop2": (301, {"Location": "/loop"}, ""),
            "/to-private": (302, {"Location": f"http://evil.test:{port}/"}, ""),
            "/to-metadata": (302, {"Location": "http://169.254.169.254/latest/meta-data/"}, ""),
            "/forbidden": (403, {}, ""),
            "/gone": (404, {}, "gone"),
        }  # fmt: skip
        if path == "/slow":
            time.sleep(1.5)
        if path == "/head-405" and head:
            status, headers, body = 405, {}, ""
        elif path in ("/head-405", "/big"):
            status, headers, body = 200, {}, "x" * 10_000_000
        else:
            status, headers, body = routes.get(path, (404, {}, ""))
        data = body.encode()
        handler.send_response(status)
        for name, value in headers.items():
            handler.send_header(name, value)
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        if not head:
            handler.wfile.write(data)

    def paths(self, host_prefix="public.test"):
        return [r["path"] for r in self.requests if r["host"].startswith(host_prefix)]


@pytest.fixture
def stub():
    server = Stub()
    yield server
    server.close()


def checker(stub, delay=0.0, allowed=None, names=None, timeout=2.0):
    names = names or {"public.test": ["127.0.0.1"], "other.test": ["127.0.0.1"], "evil.test": ["10.0.0.1"]}
    guard = AddressGuard(_allow=["127.0.0.1/32"], _resolver=_Resolver(names))
    options = ExternalOptions("django-seo-suite-linkcheck/test (+https://example.invalid/)", timeout, delay, allowed)
    return ExternalChecker(options, _guard=guard, _ports={stub.port})


class TestExternal:
    def url(self, stub, path, host="public.test"):
        return f"http://{host}:{stub.port}{path}"

    def test_outcomes(self, stub):
        check = checker(stub).check
        assert check(self.url(stub, "/ok")).outcome is None
        assert check(self.url(stub, "/temp")).outcome is None
        moved = check(self.url(stub, "/moved"))
        assert (moved.outcome, moved.final) == ("links.external_redirect", self.url(stub, "/ok"))
        assert check(self.url(stub, "/gone")).outcome == "links.external_broken"
        assert check(self.url(stub, "/forbidden")).outcome == "links.unverified"
        assert check(self.url(stub, "/loop")).outcome == "links.external_broken"

    def test_redirect_from_a_public_stub_to_a_private_address_is_refused(self, stub, no_connect):
        check = checker(stub).check
        result = check(self.url(stub, "/to-private"))
        assert result.outcome == "links.external_refused" and "non-public" in result.message
        assert "10.0.0.1" not in result.message  # reports may be shared: no internal address in them
        result = check(self.url(stub, "/to-metadata"))
        assert result.outcome == "links.external_refused"
        assert all(address[0] == "127.0.0.1" for address in no_connect)

    def test_no_cookies_auth_or_referer(self, stub):
        check = checker(stub).check
        check(self.url(stub, "/ok"))
        check(self.url(stub, "/gone"))
        for request in stub.requests:
            assert set(request["headers"]) <= {"Host", "User-Agent", "Accept", "Accept-Encoding", "Connection"}
            assert request["headers"]["User-Agent"].startswith("django-seo-suite-linkcheck/")

    def test_head_then_a_capped_get(self, stub):
        check = checker(stub)
        assert check.check(self.url(stub, "/head-405")).outcome is None
        assert [r["method"] for r in stub.requests if r["path"] == "/head-405"] == ["HEAD", "GET"]
        answer = check.client.request(self.url(stub, "/big"), "GET", 65_536)
        assert answer.status == 200 and len(answer.body) == 65_536

    def test_timeout_is_retried_once_then_broken(self, stub):
        result = checker(stub, timeout=0.3).check(self.url(stub, "/slow"))
        assert result.outcome == "links.external_broken" and "timeout" in result.message
        assert len([r for r in stub.requests if r["path"] == "/slow"]) == 4  # HEAD x2, GET x2

    def test_robots_disallow_with_star_and_dollar(self, stub):
        check = checker(stub).check
        assert check(self.url(stub, "/blocked/page")).outcome == "host:robots"
        assert check(self.url(stub, "/file.pdf")).outcome == "host:robots"
        assert check(self.url(stub, "/file.pdf?x=1")).outcome == "links.external_broken"  # not anchored: fetched (404)
        assert "/blocked/page" not in stub.paths() and stub.paths().count("/robots.txt") == 1

    def test_crawl_delay_and_per_host_rate(self, stub):
        stub.robots = "User-agent: *\nCrawl-delay: 0.4\n"
        check = checker(stub, delay=0.1)
        for path in ("/ok", "/gone", "/temp"):
            check.check(self.url(stub, path))
        starts = [r["time"] for r in stub.requests if r["host"].startswith("public.test")]
        gaps = [b - a for a, b in zip(starts, starts[1:], strict=False)]
        assert gaps and min(gaps) >= 0.38

    def test_crawl_delay_never_shortens_the_operators_delay(self, stub):
        stub.robots = "User-agent: *\nCrawl-delay: 0.1\n"
        check = checker(stub, delay=0.4)
        check.check(self.url(stub, "/ok"))
        check.check(self.url(stub, "/gone"))
        starts = [r["time"] for r in stub.requests]
        assert min(b - a for a, b in zip(starts, starts[1:], strict=False)) >= 0.38

    def test_robots_redirect_outside_the_allowed_hosts_is_not_followed(self, stub):
        stub.robots = None
        check = checker(stub, allowed=("public.test",))
        assert check.check(self.url(stub, "/ok")).outcome is None
        assert stub.paths("other.test") == []

    def test_backslash_location_is_read_like_a_browser(self, stub):
        from seo_suite.checking.external import _follow

        assert _follow("http://a.test/x/", " https:\\\\evil.test\\p ") == "https://evil.test/p"

    def test_out_of_time_leaves_the_url_unchecked(self, stub):
        from seo_suite.checking.external import OutOfTime

        check = checker(stub)
        check.deadline = time.monotonic() - 1
        with pytest.raises(OutOfTime):
            check.check(self.url(stub, "/ok"))
        assert stub.requests == []

    def test_one_request_at_a_time_per_host(self, stub):
        check = checker(stub, delay=0.05)
        threads = [threading.Thread(target=check.check, args=(self.url(stub, f"/ok?{n}"),)) for n in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert stub.max_inflight == 1

    def test_crawl_delay_parsing(self):
        text = "User-agent: other\nCrawl-delay: 30\n\nUser-agent: *\nCrawl-delay: 2\n"
        assert crawl_delay(text, "django-seo-suite-linkcheck") == 2.0
        assert crawl_delay(text, "other") == 30.0
        assert crawl_delay("User-agent: *\nDisallow: /\n", "x") is None

    def test_credentials_never_reach_the_report(self):
        assert normalise_target("http://user:secret@h.example/a", "https://x/") == "http://***@h.example/a"

    def test_unreachable_host_is_host_level(self, stub):
        result = checker(stub).check(f"http://nxdomain.test:{stub.port}/a")
        assert result.outcome == "host:unreachable" and result.host_level

    def test_allowed_hosts(self, stub):
        assert host_allowed("www.example.org", [".example.org"]) and host_allowed("example.org", [".example.org"])
        assert not host_allowed("evil-example.org", [".example.org"])
        assert host_allowed("a.b", None) and not host_allowed("a.b", [])
        assert checker(stub, allowed=("other.test",)).check(self.url(stub, "/ok")).outcome == "skip:not_allowed"


@pytest.mark.django_db
class TestExternalCommand:
    @pytest.fixture
    def external(self, stub, monkeypatch):
        from seo_suite.checking import linkphase

        real = linkphase.LinkPhase._make_checker

        def make(self):
            made = real(self)
            test = checker(stub, delay=0.0)
            test.deadline, test.allowed_hosts = made.deadline, made.allowed_hosts
            return test

        monkeypatch.setattr(linkphase.LinkPhase, "_make_checker", make)
        return stub

    def test_end_to_end(self, site, external):
        port = external.port
        hrefs = [f"http://public.test:{port}/ok", f"http://public.test:{port}/gone",
                 f"http://public.test:{port}/moved", f"http://evil.test:{port}/x",
                 f"http://nxdomain.test:{port}/a", f"http://nxdomain.test:{port}/b"]  # fmt: skip
        pages(**{"/a/": page_with(*hrefs), "/b/": page_with(*hrefs)})
        code, found, _out, _err = run_links("/a/", "/b/", extra=("--external",))
        by_rule: dict[str, list] = {}
        for finding in found:
            by_rule.setdefault(finding["rule"], []).append(finding)
        assert code == 0  # external problems are warnings at most
        assert len(by_rule["links.external_broken"]) == 3  # /gone twice, nxdomain once for the host
        host = [f for f in by_rule["links.external_broken"] if f["path"] == "nxdomain.test"]
        assert host[0]["detail"]["links"] == 4 and host[0]["detail"]["pages"] == 2
        assert {f["detail"]["final"] for f in by_rule["links.external_redirect"]} == {f"http://public.test:{port}/ok"}
        assert len(by_rule["links.external_refused"]) == 2
        assert external.paths().count("/gone") == 2  # HEAD and GET, once for both pages

    def test_one_dead_host_among_healthy_ones_is_no_blocked_server(self, site, external):
        port = external.port
        pages(**{"/a/": page_with(f"http://public.test:{port}/ok", f"http://nxdomain.test:{port}/a")})
        _code, found, _out, err = run_links("/a/", extra=("--external",))
        assert [f["path"] for f in found if f["rule"] == "links.external_broken"] == ["nxdomain.test"]
        assert "may block outbound HTTP" not in err

    def test_no_host_reached_says_outbound_http_may_be_blocked(self, site, external):
        pages(**{"/a/": page_with(f"http://nxdomain.test:{external.port}/a")})
        _code, _found, _out, err = run_links("/a/", extra=("--external",))
        assert "may block outbound HTTP" in err

    def test_external_is_off_without_the_flag(self, site, stub):
        pages(**{"/a/": page_with(f"http://public.test:{stub.port}/gone")})
        _code, found, _out, err = run_links("/a/")
        assert not [f for f in found if f["rule"].startswith("links.")]
        assert "1 external link targets not checked (add --external)" in err
        assert stub.requests == []


@pytest.mark.django_db
class TestSettings:
    def test_bad_values_are_e050(self):
        from seo_suite.checking.config import CheckSettings, settings_errors

        problems = settings_errors({**settings.SEO_SUITE.get("CHECKS", {}), **_defaults(),
                                    "EXTERNAL_HOSTS": "example.org", "USER_AGENT": "bad\r\nX-Injected: 1"})  # fmt: skip
        assert any("EXTERNAL_HOSTS" in p for p in problems) and any("USER_AGENT" in p for p in problems)
        assert settings_errors({**_defaults(), "EXTERNAL_HOSTS": ["ok.example", "not a host"]})
        assert not settings_errors({**_defaults(), "EXTERNAL_HOSTS": [".example.org"], "USER_AGENT": "MyBot/1"})
        values = CheckSettings({**_defaults(), "USER_AGENT": "bad\n"})
        assert values.link_user_agent.startswith("django-seo-suite-linkcheck/")


def _defaults() -> dict:
    from seo_suite.conf import DEFAULTS

    return dict(DEFAULTS["CHECKS"])

