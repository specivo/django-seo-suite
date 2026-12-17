"""RFC 9309 robots.txt parsing and matching (seo_suite.robots_match).

The examples come from RFC 9309: section 2.2.2 (percent-encoding), 2.2.3 (special
characters) and 5.1/5.2 (the example file and longest match).
"""

import pytest

from seo_suite.robots_match import (
    Group,
    Rule,
    groups_for,
    is_allowed,
    normalise_path,
    parse,
    path_matches,
    records,
    user_agent_matches,
)

# RFC 9309, section 5.1.
RFC_EXAMPLE = """\
User-Agent: *
Disallow: *.gif$
Disallow: /example/
Allow: /publications/

User-Agent: foobot
Disallow:/
Allow:/example/page.html
Allow:/example/allowed.gif

User-Agent: barbot
User-Agent: bazbot
Disallow: /example/page.html

User-Agent: quxbot

EOF
"""


class TestRecords:
    def test_keys_lower_cased_values_stripped_comments_removed(self):
        text = "USER-AGENT:  Foo  # a comment\n# only a comment\n\nDisallow: /x#frag\nnot a record\n"
        assert [(r.line, r.key, r.value) for r in records(text)] == [
            (1, "user-agent", "Foo"),
            (4, "disallow", "/x"),
        ]

    def test_crlf_cr_and_bom(self):
        text = "\ufeffUser-agent: a\r\nDisallow: /b\rAllow: /c"
        assert [(r.key, r.value) for r in records(text)] == [("user-agent", "a"), ("disallow", "/b"), ("allow", "/c")]


class TestParse:
    def test_rfc_example_groups(self):
        groups = parse(RFC_EXAMPLE)
        assert [g.user_agents for g in groups] == [("*",), ("foobot",), ("barbot", "bazbot"), ("quxbot",)]
        assert groups[0].rules == (
            Rule(False, "*.gif$", 2),
            Rule(False, "/example/", 3),
            Rule(True, "/publications/", 4),
        )
        assert groups[3].rules == ()

    def test_rules_before_any_user_agent_are_ignored(self):
        assert parse("Disallow: /\nUser-agent: a\nAllow: /x\n") == (Group(("a",), (Rule(True, "/x", 3),), 2),)

    def test_other_records_do_not_end_a_group(self):
        groups = parse("User-agent: a\nSitemap: https://e.com/s.xml\nCrawl-delay: 5\nDisallow: /x\n")
        assert groups == (Group(("a",), (Rule(False, "/x", 4),), 1),)

    def test_user_agent_after_rules_starts_a_new_group(self):
        groups = parse("User-agent: a\nDisallow: /x\nUser-agent: b\nDisallow: /y\n")
        assert [g.user_agents for g in groups] == [("a",), ("b",)]

    def test_comment_and_blank_lines_do_not_end_a_group(self):
        groups = parse("User-agent: a\n\n# c\nUser-agent: b\n\nDisallow: /\n")
        assert [g.user_agents for g in groups] == [("a", "b")]


class TestUserAgentMatching:
    @pytest.mark.parametrize("value", ["foobot", "FooBot", "FOOBOT", " foobot ", "FooBot/2.1"])
    def test_case_insensitive_and_version_suffix(self, value):
        assert user_agent_matches(value, "foobot")

    @pytest.mark.parametrize("value", ["foobot-news", "foo", "*", ""])
    def test_no_partial_or_star_match(self, value):
        assert not user_agent_matches(value, "foobot")

    def test_matching_groups_are_combined(self):
        groups = parse("User-agent: a\nDisallow: /x\n\nUser-agent: *\nDisallow: /\n\nUser-agent: A\nAllow: /y\n")
        assert [g.user_agents for g in groups_for(groups, "a")] == [("a",), ("A",)]

    def test_star_groups_when_none_names_the_crawler(self):
        groups = parse("User-agent: a\nDisallow: /x\n\nUser-agent: *\nDisallow: /\n")
        assert [g.user_agents for g in groups_for(groups, "other")] == [("*",)]

    def test_no_group_at_all(self):
        assert groups_for(parse("User-agent: a\nDisallow: /\n"), "other") == ()


class TestPathMatching:
    @pytest.mark.parametrize(
        ("pattern", "path", "expected"),
        [
            ("/fish", "/fish", True),
            ("/fish", "/fish.html", True),
            ("/fish", "/Fish.asp", False),  # case-sensitive
            ("/fish*", "/fishheads/yummy.html", True),
            ("/fish/", "/fish", False),
            ("/*.php", "/folder/filename.php?parameters", True),
            ("/*.php$", "/filename.php", True),
            ("/*.php$", "/filename.php?parameters", False),
            ("/fish*.php", "/fishheads/catfish.php?parameters", True),
            ("/fish*.php", "/Fish.PHP", False),
            ("*.gif$", "/a/b.gif", True),
            ("*.gif$", "/a/b.gif.png", False),
            ("/a*b*c", "/aXbYc", True),
            ("/a*b*c", "/aXcYb", False),
            ("/a*b$", "/ab", True),
            ("/ab*b$", "/ab", False),  # the two pieces may not overlap
            ("", "/anything", False),
            ("/", "/anything", True),
            ("/$", "/", True),
            ("/$", "/x", False),
        ],
    )
    def test_patterns(self, pattern, path, expected):
        assert path_matches(pattern, path) is expected

    def test_many_stars_on_a_long_path_stay_fast(self):
        # A regex translation would backtrack badly here.
        assert not path_matches("/" + "a*" * 30 + "b", "/" + "a" * 5000)


class TestPercentEncoding:
    """RFC 9309, section 2.2.2."""

    @pytest.mark.parametrize(
        ("pattern", "path"),
        [
            ("/foo/bar?baz=quz", "/foo/bar?baz=quz"),
            ("/foo/bar/ツ", "/foo/bar/%E3%83%84"),
            ("/foo/bar/%E3%83%84", "/foo/bar/%E3%83%84"),
            ("/foo/bar/%62%61%7A", "/foo/bar/baz"),
            ("/foo/bar/%e3%83%84", "/foo/bar/%E3%83%84"),
        ],
    )
    def test_rfc_table(self, pattern, path):
        assert path_matches(pattern, path)

    def test_reserved_escapes_stay_encoded(self):
        assert normalise_path("/a%2Fb") == "/a%2Fb"
        assert not path_matches("/a/b", "/a%2Fb")

    def test_unreserved_escapes_are_decoded(self):
        assert normalise_path("/%7Euser/%41") == "/~user/A"


class TestIsAllowed:
    @pytest.mark.parametrize(
        ("agent", "path", "expected"),
        [
            # foobot has its own group: the * group does not apply.
            ("foobot", "/", False),
            ("foobot", "/example/page.html", True),
            ("foobot", "/example/allowed.gif", True),
            ("foobot", "/example/other.gif", False),
            ("barbot", "/example/page.html", False),
            ("bazbot", "/example/page.html", False),
            ("barbot", "/example/other.html", True),
            ("quxbot", "/example/page.html", True),  # an empty group allows everything
            ("otherbot", "/example/page.html", False),
            ("otherbot", "/publications/x", True),
            # Allow /publications/ (14 octets) is longer than Disallow *.gif$ (6): the allow wins.
            ("otherbot", "/publications/x.gif", True),
            ("otherbot", "/a.gif", False),
            ("otherbot", "/about", True),
        ],
    )
    def test_rfc_example(self, agent, path, expected):
        assert is_allowed(RFC_EXAMPLE, agent, path) is expected

    def test_longest_match_rfc_5_2(self):
        text = "User-Agent: foobot\nAllow: /example/page/\nDisallow: /example/page/disallowed.gif\n"
        assert is_allowed(text, "foobot", "/example/page/")
        assert not is_allowed(text, "foobot", "/example/page/disallowed.gif")

    def test_allow_wins_a_tie(self):
        assert is_allowed("User-agent: *\nDisallow: /page\nAllow: /page\n", "a", "/page")
        assert is_allowed("User-agent: a\nDisallow: /\n\nUser-agent: a\nAllow: /\n", "a", "/x")

    def test_empty_disallow_allows_everything(self):
        assert is_allowed("User-agent: *\nDisallow:\n", "a", "/x")

    def test_robots_txt_is_always_allowed(self):
        assert is_allowed("User-agent: *\nDisallow: /\n", "a", "/robots.txt")
        assert not is_allowed("User-agent: *\nDisallow: /\n", "a", "/robots.txt.bak")

    def test_no_robots_txt_allows_everything(self):
        assert is_allowed("", "a", "/x")

    def test_accepts_parsed_groups(self):
        assert not is_allowed(parse("User-agent: a\nDisallow: /\n"), "A", "/x")

    def test_managed_block_style_groups(self):
        text = "User-agent: *\nAllow: /\n\nUser-agent: GPTBot\nDisallow: /\n"
        assert not is_allowed(text, "GPTBot", "/page")
        assert is_allowed(text, "Googlebot", "/page")


class TestReviewCases:
    """Cases found in review."""

    def test_empty_path_is_the_root(self):
        assert not is_allowed("User-agent: *\nDisallow: /\n", "a", "")

    @pytest.mark.parametrize("path", ["page", "https://example.com/"])
    def test_relative_path_or_url_is_refused(self, path):
        with pytest.raises(ValueError):
            is_allowed("User-agent: *\nDisallow: /\n", "a", path)

    def test_query_only_path_is_on_the_root(self):
        assert not is_allowed("User-agent: *\nDisallow: /$\nDisallow: /?\n", "a", "?a=1")

    def test_version_after_a_space(self):
        assert user_agent_matches("GPTBot 1.0", "gptbot")

    def test_only_cr_lf_crlf_end_lines(self):
        assert [(r.key, r.value) for r in records("User-agent: *\x85Disallow: /")] == [
            ("user-agent", "*\x85Disallow: /")
        ]
