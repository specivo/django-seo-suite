"""build_hreflang_alternates: languages, x-default and absolute URLs."""

from django.test import RequestFactory, override_settings

from seo_suite.hreflang import build_hreflang_alternates
from seo_suite.metadata import HreflangAlt


def _request(path="/en/about/", secure=False):
    return RequestFactory().get(path, secure=secure)


class TestLanguages:
    def test_one_entry_per_language_plus_x_default(self):
        alts = build_hreflang_alternates("/en/about/", _request())
        assert alts == [
            HreflangAlt("en", "https://testserver/en/about/"),
            HreflangAlt("ru", "https://testserver/ru/about/"),
            HreflangAlt("th", "https://testserver/th/about/"),
            HreflangAlt("x-default", "https://testserver/en/about/"),  # LANGUAGE_CODE=en
        ]

    def test_languages_argument(self):
        alts = build_hreflang_alternates("/en/about/", _request(), languages=["ru"], include_x_default=False)
        assert alts == [HreflangAlt("ru", "https://testserver/ru/about/")]

    def test_include_x_default_false(self):
        alts = build_hreflang_alternates("/en/about/", _request(), include_x_default=False)
        assert {a.lang for a in alts} == {"en", "ru", "th"}

    @override_settings(SEO_SUITE={"HREFLANG_X_DEFAULT": False})
    def test_setting_disables_x_default(self):
        alts = build_hreflang_alternates("/en/about/", _request())
        assert "x-default" not in {a.lang for a in alts}

    def test_non_i18n_path_unchanged_per_language(self):
        alts = build_hreflang_alternates("/plain/", include_x_default=False)
        assert {a.lang for a in alts} == {"en", "ru", "th"}
        assert all(a.href == "/plain/" for a in alts)


class TestAbsoluteUrls:
    def test_without_request_or_domain_paths_stay_relative(self):
        alts = build_hreflang_alternates("/en/about/", include_x_default=False)
        assert {a.lang: a.href for a in alts} == {"en": "/en/about/", "ru": "/ru/about/", "th": "/th/about/"}

    def test_http_request_yields_https_with_force_https(self):
        alts = build_hreflang_alternates("/en/about/", _request(secure=False), include_x_default=False)
        assert all(a.href.startswith("https://testserver/") for a in alts)

    @override_settings(SEO_SUITE={"FORCE_HTTPS_CANONICAL": False})
    def test_request_scheme_without_force_https(self):
        alts = build_hreflang_alternates("/en/about/", _request(secure=False), include_x_default=False)
        assert all(a.href.startswith("http://testserver/") for a in alts)

    @override_settings(SEO_SUITE={"CANONICAL_DOMAIN": "example.com"})
    def test_canonical_domain_wins_over_request_host(self):
        alts = build_hreflang_alternates("/en/about/", _request(), include_x_default=False)
        assert {a.lang: a.href for a in alts}["ru"] == "https://example.com/ru/about/"

    @override_settings(SEO_SUITE={"CANONICAL_DOMAIN": "example.com"})
    def test_canonical_domain_without_request(self):
        alts = build_hreflang_alternates("/en/about/", include_x_default=False)
        assert {a.lang: a.href for a in alts}["th"] == "https://example.com/th/about/"
