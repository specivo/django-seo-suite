"""Redirect manager: the pure helpers (normalisation, keys, target kinds, regex safety)."""

import re
import time

import pytest
from django.apps import apps as _apps

if not _apps.is_installed("seo_suite.contrib.redirects"):
    pytest.skip("redirects contrib app not installed", allow_module_level=True)

from seo_suite.contrib.redirects import normalise  # noqa: E402
from seo_suite.contrib.redirects.regex import (  # noqa: E402
    MAX_PATTERN_LENGTH,
    MAX_REGEX_PATH,
    expand_target,
    pattern_problem,
    template_problem,
)


class TestNormalisePath:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("/a/", "/a"),
            ("/a", "/a"),
            ("a/b/", "/a/b"),
            ("//a///b//", "/a/b"),
            ("/", "/"),
            ("", "/"),
            ("///", "/"),
        ],
    )
    def test_slashes(self, raw, expected):
        assert normalise.normalise_path(raw) == expected

    def test_percent_encoding_is_canonical(self):
        forms = ["/café", "/caf%C3%A9", "/caf%c3%a9", "/caf%c3%A9/"]
        assert {normalise.normalise_path(form) for form in forms} == {"/caf%C3%A9"}

    def test_spaces_and_reserved_characters(self):
        assert normalise.normalise_path("/a b") == "/a%20b"
        assert normalise.normalise_path("/a%20b") == "/a%20b"
        assert normalise.normalise_path("/a:b@c!$&'()*+,;=") == "/a:b@c!$&'()*+,;="

    def test_case_is_kept(self):
        assert normalise.normalise_path("/About") == "/About"
        assert normalise.normalise_path("/About") != normalise.normalise_path("/about")

    def test_bytes_that_are_not_utf8_survive(self):
        assert normalise.normalise_path("/x%FF") == "/x%FF"

    def test_backslash_is_encoded(self):
        assert normalise.normalise_path("/\\evil") == "/%5Cevil"

    @pytest.mark.parametrize("raw", ["/a?b=1", "/a#top", "/?"])
    def test_query_and_fragment_are_refused(self, raw):
        with pytest.raises(ValueError):
            normalise.normalise_path(raw)

    def test_not_a_string(self):
        with pytest.raises(TypeError):
            normalise.normalise_path(None)


class TestKeys:
    def test_match_key_is_64_hex(self):
        key = normalise.match_key("exact", "", "/a")
        assert re.fullmatch(r"[0-9a-f]{64}", key)

    def test_language_and_type_change_the_key(self):
        keys = {
            normalise.match_key("exact", "", "/a"),
            normalise.match_key("exact", "en", "/a"),
            normalise.match_key("regex", "", "/a"),
        }
        assert len(keys) == 3

    def test_site_scope(self):
        from seo_suite.site_scope import site_scope

        assert site_scope(None) == 0
        assert site_scope(7) == 7

    def test_language_normalised(self):
        assert normalise.normalise_language(" en_US ") == "en-us"
        assert normalise.normalise_language(None) == ""

    def test_target_key(self):
        assert normalise.target_key("/new/?x=1#f") == normalise.target_key("/new")
        assert normalise.target_key("https://example.com/new") == ""
        assert normalise.target_key("") == ""


class TestTargetKind:
    @pytest.mark.parametrize(
        ("target", "kind"),
        [
            ("", normalise.TARGET_NONE),
            ("/new/", normalise.TARGET_INTERNAL),
            ("/new/?a=1#b", normalise.TARGET_INTERNAL),
            ("https://example.com/x", normalise.TARGET_EXTERNAL),
            ("http://example.com", normalise.TARGET_EXTERNAL),
            ("//evil.example/x", normalise.TARGET_INVALID),
            ("/\\evil.example", normalise.TARGET_INVALID),
            ("javascript:alert(1)", normalise.TARGET_INVALID),
            ("ftp://example.com/", normalise.TARGET_INVALID),
            ("new-page", normalise.TARGET_INVALID),
            ("/a\r\nSet-Cookie: x=1", normalise.TARGET_INVALID),
            (" /a", normalise.TARGET_INVALID),
            ("https://exa mple.com/", normalise.TARGET_INVALID),
            ("https:///nohost", normalise.TARGET_INVALID),
        ],
    )
    def test_kinds(self, target, kind):
        assert normalise.target_kind(target) == kind


class TestPatternProblem:
    @pytest.mark.parametrize(
        "pattern",
        [
            r"/old/(.*)",
            r"/blog/(\d+)/([^/]+)",
            r"/(?P<slug>[a-z0-9-]+)",
            r"/a/(.*)/(.*)",
            r"/(foo|bar)+",
            r"/x{1,3}",
        ],
    )
    def test_accepted(self, pattern):
        assert pattern_problem(pattern) is None

    @pytest.mark.parametrize(
        "pattern",
        [
            r"/(a+)+",
            r"/(a*)*b",
            r"/(.*)*",
            r"/((ab)*c)+",
            r"/(a|a)*",
            r"/(a|ab)+",
            r"/(.*)/(.*)/(.*)",
            r"/(\w+\s?)+$",
        ],
    )
    def test_backtracking_shapes_refused(self, pattern):
        assert pattern_problem(pattern)

    def test_too_long(self):
        assert pattern_problem("/" + "a" * MAX_PATTERN_LENGTH)

    def test_does_not_compile(self):
        assert "compile" in pattern_problem("/(unclosed")

    def test_empty(self):
        assert pattern_problem("")

    def test_accepted_patterns_are_fast_on_hostile_paths(self):
        # The worst accepted shape (two wildcards) on the longest path the lookup tests.
        compiled = re.compile(r"/a/(.*)/(.*)x")
        path = "/a/" + "/" * 1990
        start = time.perf_counter()
        assert compiled.fullmatch(path) is None
        assert time.perf_counter() - start < 1.0


class TestTemplateProblem:
    def test_valid_references(self):
        assert template_problem(r"/old/(.*)", r"/new/\1") is None
        assert template_problem(r"/old/(?P<slug>.*)", r"/new/\g<slug>") is None
        assert template_problem(r"/old/(.*)", r"https://example.com/\1") is None

    def test_unknown_group(self):
        assert template_problem(r"/old/(.*)", r"/new/\2")
        assert template_problem(r"/old/(.*)", r"/new/\g<missing>")

    def test_reference_in_host_refused(self):
        assert template_problem(r"/(.*)", r"https://\1.example.com/")
        assert template_problem(r"/(.*)", r"https://example.com\1")


class TestExpandTarget:
    def test_internal(self):
        found = re.compile(r"/old/(.*)").fullmatch("/old/page")
        assert expand_target(found, r"/new/\1") == "/new/page"

    def test_open_redirect_through_internal_target_refused(self):
        found = re.compile(r"/(.*)").fullmatch("//evil.example")
        assert expand_target(found, r"/\1") is None

    def test_backslash_host_refused(self):
        found = re.compile(r"/(.*)").fullmatch("/\\evil.example")
        assert expand_target(found, r"/\1") is None

    def test_external_host_kept(self):
        found = re.compile(r"/go/(.*)").fullmatch("/go/@evil.example")
        assert expand_target(found, r"https://example.com/\1") == "https://example.com/@evil.example"

    def test_control_character_from_template_escape_refused(self):
        found = re.compile(r"/old/(.*)").fullmatch("/old/x")
        assert expand_target(found, "/new/\\n\\1") is None


# --- backtracking: shapes that passed an earlier, slash-only heuristic ----------

BACKTRACKING = [
    r"/blog/([^/]+)-([^/]+)-([^/]+)\.html",  # three wide repeats separated by a literal they match
    r"/[^/]*[^/]*[^/]*!",
    r"/[^/]*[^/]*[^/]*[^/]*!",
    r"^/a/[^/]*[^/]*[^/]*[^/]*x$",
    r"/\w*\w*\w*\w*!",
    r"/a*a*a*a*a*!",
    r"/(?:-a)*(?:-a)*(?:-a)*!",
    r"/[^/]{0,999}[^/]{0,999}[^/]{0,999}!",  # large bounded ranges count as wide
    r"/x[^/]*[^/]*y",  # two adjacent repeats over the same characters
    r"/(\w+)\d*",  # adjacent repeats whose sets overlap
    r"/[^/]*-?[^/]*x",  # an optional part does not separate them
    r"/a?a?a?a?a?a?a?a?a?a?a?aaaaaaaaaaa",  # too many optional parts
    r"/(?:[^/]*){20}x",  # a fixed count around a wide repeat
    r"/(?:a|aa*){30}",  # a fixed count around overlapping alternatives
    r"/(?:[a-z]+/){3}x",
    r"/(?:a{1,3}){4}b",
]

REALISTIC = [
    r"/blog/(\d{4})/(\d{2})/([^/]+)",
    r"/products/(?P<slug>[\w-]+)/?",
    r"/(\d+)-(.*)",
    r"/a/([^/]*)/(.*)",
    r"/([^/]+)-([^/]+)\.html",
    r"/(en|de|fr)/(.*)",
    r"/(?:[a-z]+-)?(\d+)",
    r"/archive/[0-9]{4}/([0-9]{2})",
    r"/(?:[a-z]{2}/){1,3}(.*)",
]


class TestBacktracking:
    @pytest.mark.parametrize("pattern", BACKTRACKING)
    def test_refused(self, pattern):
        assert pattern_problem(pattern)

    @pytest.mark.parametrize("pattern", REALISTIC)
    def test_allowed_and_fast_at_the_path_cap(self, pattern):
        assert pattern_problem(pattern) is None
        compiled = re.compile(pattern)
        for char in "-/a.1":
            path = ("/" + char * MAX_REGEX_PATH)[:MAX_REGEX_PATH]
            started = time.perf_counter()
            compiled.fullmatch(path)
            assert time.perf_counter() - started < 0.05

    @pytest.mark.parametrize(
        "pattern",
        [
            r"/shop(?:/[^/]+){2}",  # the segment shape at its limit
            r"/(.*)-(.*)x",  # two wide repeats split by a literal they both match
            r"^/[^/]*" + "(?:a|aa)" * 6 + r"[^/]*c$",  # the alternatives limit next to wide repeats
            r"/(?:[a-z]+-)?(\d+)",
        ],
    )
    def test_worst_accepted_patterns_are_fast_on_adversarial_paths(self, pattern):
        assert pattern_problem(pattern) is None
        compiled = re.compile(pattern)
        paths = [
            ("/" + "a" * MAX_REGEX_PATH)[: MAX_REGEX_PATH - 2] + "cX",
            ("/" + "-" * MAX_REGEX_PATH)[:MAX_REGEX_PATH],
            ("/" + "/a" * MAX_REGEX_PATH)[:MAX_REGEX_PATH],
            ("/" + "a-" * MAX_REGEX_PATH)[:MAX_REGEX_PATH],
        ]
        for path in paths:
            started = time.perf_counter()
            compiled.fullmatch(path)
            assert time.perf_counter() - started < 0.05

    def test_path_cap_is_well_below_the_source_cap(self):
        assert MAX_REGEX_PATH <= 512 < normalise.MAX_LENGTH


class TestTemplateRefusals:
    def test_octal_zero_reference(self):
        assert template_problem(r"/a/(.*)", r"/n/\0")

    def test_group_right_after_the_leading_slash(self):
        assert template_problem(r"/a/(.*)", r"/\1")
        assert template_problem(r"/a/(.*)", r"/new/\1") is None
