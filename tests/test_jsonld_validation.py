"""Local JSON-LD validation: every rule (a positive and a negative case), limits, the profiles' own
output, the test helper, the ``jsonld.*`` rules of ``seo_check`` and the admin forms."""

from __future__ import annotations

import datetime
import json
import socket
import urllib.request

import pytest
from django.apps import apps
from django.test import Client, override_settings

from seo_suite.providers import Context
from seo_suite.schema import build_profiles, schema_registry, validate_jsonld
from seo_suite.schema.registry import SchemaProfile
from seo_suite.schema.types import TYPES, type_table
from seo_suite.schema.validation import MAX_DEPTH, MAX_NODES, RULES, date_problem, validate_blocks
from seo_suite.testing import assert_valid_jsonld
from tests.check_urls import HOST, Spec
from tests.test_seo_check import check_settings, findings, pages, reset  # noqa: F401 - reset is autouse

CTX = "https://schema.org"
SEOPATH = apps.is_installed("seo_suite.contrib.seopath")
SEOOBJECT = apps.is_installed("seo_suite.contrib.seoobject")


def ids(found) -> list[str]:
    return [f.rule_id for f in found]


def only(rule_id: str, data) -> list:
    return [f for f in validate_jsonld(data) if f.rule_id == rule_id]


def product(**extra) -> dict:
    data = {
        "@context": CTX, "@type": "Product", "name": "Lamp", "image": "https://e.com/lamp.png",
        "description": "A lamp", "sku": "L1", "brand": {"@type": "Brand", "name": "Acme"},
        "offers": {"@type": "Offer", "price": "9.50", "priceCurrency": "EUR",
                   "availability": "https://schema.org/InStock", "priceValidUntil": "2027-01-31"},
    }  # fmt: skip
    data.update(extra)
    return data


def article(**extra) -> dict:
    data = {
        "@context": CTX, "@type": "Article", "headline": "News", "image": "https://e.com/a.png",
        "datePublished": "2026-05-07T08:00:00+02:00", "dateModified": "2026-05-08T08:00:00Z",
        "author": {"@type": "Person", "name": "Jane", "url": "https://e.com/jane/"},
        "mainEntityOfPage": "https://e.com/news/",
    }  # fmt: skip
    data.update(extra)
    return data


def crumbs(*elements) -> dict:
    return {"@context": CTX, "@type": "BreadcrumbList", "itemListElement": list(elements)}


def crumb(position, name="Home", item="https://e.com/") -> dict:
    element = {"@type": "ListItem", "position": position, "name": name}
    if item is not None:
        element["item"] = item
    return element


class TestCleanDocuments:
    @pytest.mark.parametrize("data", [product(), article(), crumbs(crumb(1), crumb(2, "Shop", None))])
    def test_a_complete_document_has_no_findings(self, data):
        assert validate_jsonld(data) == []

    def test_json_text_dict_and_list_are_accepted(self):
        assert validate_jsonld(json.dumps(product())) == []
        assert validate_jsonld([product(), article()]) == []

    def test_findings_have_no_url_a_severity_and_a_json_path(self):
        (finding,) = only("jsonld.required", product(offers={"@type": "Offer", "price": "1"}))
        assert finding.url is None and finding.severity == "error"
        assert finding.path == "$.offers.priceCurrency"

    def test_every_rule_id_is_a_registered_seo_check_rule(self):
        from seo_suite.checking import rule_registry

        assert set(RULES) <= set(rule_registry.ids())


class TestSyntaxShapeContextType:
    def test_syntax(self):
        assert ids(validate_jsonld('{"@context": "https://schema.org", ')) == ["jsonld.syntax"]
        assert only("jsonld.syntax", json.dumps(product())) == []

    def test_escaped_script_text_is_valid_json(self):
        from seo_suite.schema import default_serializer

        text = str(default_serializer(product(name="</script><b>")))
        assert "<" not in text and validate_jsonld(text) == []

    @pytest.mark.parametrize("data", [[], [1, 2], "3", 4, None, {"@context": CTX, "@graph": [1]}])
    def test_shape(self, data):
        assert "jsonld.shape" in ids(validate_jsonld(json.dumps(data) if data == "3" else data))

    def test_shape_ok_for_graph_and_lists(self):
        graph = {"@context": CTX, "@graph": [{k: v for k, v in product().items() if k != "@context"}]}
        assert only("jsonld.shape", graph) == [] and validate_jsonld(graph) == []

    def test_context_missing_or_wrong(self):
        data = product()
        del data["@context"]
        assert [f.path for f in only("jsonld.context", data)] == ["$"]
        wrong = only("jsonld.context", product(**{"@context": "https://example.com/vocab"}))
        assert wrong[0].severity == "error" and wrong[0].path == "$.@context"

    def test_context_http_is_info(self):
        (finding,) = only("jsonld.context", product(**{"@context": "http://schema.org/"}))
        assert finding.severity == "info"

    @pytest.mark.parametrize("context", ["https://schema.org/", ["https://schema.org", {"x": "y"}],
                                         {"@vocab": "https://schema.org/"}])  # fmt: skip
    def test_context_forms_accepted(self, context):
        assert only("jsonld.context", product(**{"@context": context})) == []

    def test_type_missing_on_top_level_or_malformed(self):
        data = product()
        del data["@type"]
        assert [f.path for f in only("jsonld.type", data)] == ["$"]
        assert only("jsonld.type", product(**{"@type": 3}))[0].path == "$.@type"
        assert only("jsonld.type", product(**{"@type": ["Product", ""]}))
        assert only("jsonld.type", product(offers={"@type": {"x": 1}, "price": "1"}))

    def test_type_lists_and_prefixes(self):
        assert validate_jsonld(product(**{"@type": ["Product", "https://schema.org/Thing"]})) == []
        assert validate_jsonld(product(**{"@type": "https://schema.org/Product"})) == []

    def test_untyped_nested_objects_are_not_type_errors(self):
        assert only("jsonld.type", product(address={"streetAddress": "1 Road"})) == []


class TestRequiredRecommended:
    @pytest.mark.parametrize(
        ("data", "path"),
        [
            (product(name=""), "$.name"),
            ({k: v for k, v in product().items() if k != "offers"}, "$.offers"),
            (product(offers={"@type": "Offer", "priceCurrency": "EUR"}), "$.offers.price"),
            (product(offers={"@type": "Offer", "price": "1", "priceCurrency": "euro"}), "$.offers.priceCurrency"),
            ({"@context": CTX, "@type": "WebSite", "url": "https://e.com/"}, "$.name"),
            ({"@context": CTX, "@type": "Person"}, "$.name"),
            (crumbs(), "$.itemListElement"),
            (crumbs(crumb(1, item=None), crumb(2)), "$.itemListElement[0].item"),
            (crumbs(crumb(2), crumb(2)), "$.itemListElement[1].position"),
            (crumbs(crumb(0)), "$.itemListElement[0].position"),
            (crumbs(crumb(True)), "$.itemListElement[0].position"),
            (crumbs({"@type": "ListItem", "position": 1}), "$.itemListElement[0].name"),
            (crumbs("https://e.com/"), "$.itemListElement[0]"),
            ({"@context": CTX, "@type": "ImageObject", "caption": "x"}, "$.url"),
            ({"@context": CTX, "@type": "Question", "name": "q"}, "$.acceptedAnswer"),
            (product(name="   "), "$.name"),
        ],
    )
    def test_required(self, data, path):
        assert path in [f.path for f in only("jsonld.required", data)]

    def test_required_alternatives(self):
        assert only("jsonld.required", product(offers=None, review={"@type": "Review", "author": "x"})) == []
        spec = {"@type": "Offer", "priceSpecification": {"price": "1", "priceCurrency": "EUR"}}
        assert only("jsonld.required", product(offers=spec)) == []
        assert only("jsonld.required", {"@context": CTX, "@type": "Person", "alternateName": "J"}) == []
        assert only("jsonld.required", crumbs(crumb("1"), crumb(2, item={"@id": "https://e.com/2", "name": "x"}))) == []

    def test_article_has_no_required_properties(self):
        assert only("jsonld.required", {"@context": CTX, "@type": "Article"}) == []

    def test_aliases_use_the_article_table(self):
        found = only("jsonld.recommended", {"@context": CTX, "@type": "NewsArticle", "headline": "x"})
        assert {f.path for f in found} >= {"$.image", "$.author"}
        assert only("jsonld.unknown_type", {"@context": CTX, "@type": "BlogPosting"}) == []

    def test_recommended(self):
        found = only("jsonld.recommended", {k: v for k, v in product().items() if k != "sku"})
        assert [(f.path, f.severity) for f in found] == [("$.sku", "info")]
        assert only("jsonld.recommended", product()) == []

    def test_availability_is_an_item_availability_value(self):
        offer = {"@type": "Offer", "price": "1", "priceCurrency": "EUR", "availability": "in stock"}
        assert only("jsonld.recommended", product(offers=offer))[0].path == "$.offers.availability"
        offer["availability"] = "InStock"
        assert only("jsonld.recommended", product(offers=offer)) == []


class TestUrlsAndDates:
    @pytest.mark.parametrize("value", ["/lamp.png", "lamp.png", "ftp://e.com/a", "javascript:alert(1)", "//e.com/a"])
    def test_url_must_be_absolute_http(self, value):
        assert only("jsonld.url", product(image=value))[0].path == "$.image"

    def test_url_lists_and_good_urls(self):
        found = only("jsonld.url", {"@context": CTX, "@type": "Organization", "sameAs": ["https://x.com/a", "/b"]})
        assert [f.path for f in found] == ["$.sameAs[1]"]
        assert only("jsonld.url", product(image=["https://e.com/a.png", "http://e.com/b.png"])) == []
        assert only("jsonld.url", crumbs(crumb(1, item="/shop/")))[0].path == "$.itemListElement[0].item"

    @pytest.mark.parametrize(
        "value",
        ["2026-05-07", "2026-05-07T08:00", "2026-05-07T08:00:00Z", "2026-05-07T08:00:00.123+02:00",
         "2026-05-07T08:00:00+0200", "2026-05-07T08:00:00-05", "2024-02-29"],
    )  # fmt: skip
    def test_iso_dates_accepted(self, value):
        assert date_problem(value) is None

    @pytest.mark.parametrize(
        "value", ["07/05/2026", "2026-5-7", "2026-02-30", "2026-05-07 08:00", "2026-05-07T25:00", "2026", 20260507,
                  "2026-05-07T08:00+25:00", "２０２６-05-07"],
    )  # fmt: skip
    def test_bad_dates(self, value):
        assert date_problem(value) is not None
        assert only("jsonld.date", article(datePublished=value))[0].path == "$.datePublished"

    def test_date_with_z_validates_the_same_on_every_python(self):
        """The validator uses its own pattern, not ``fromisoformat`` (which rejects ``Z`` on 3.10)."""
        assert validate_jsonld(article(datePublished="2026-05-07T08:00:00Z")) == []

    def test_date_without_timezone_is_info(self):
        (finding,) = only("jsonld.date_no_timezone", article(dateModified="2026-05-07T08:00:00"))
        assert finding.severity == "info" and finding.path == "$.dateModified"
        assert only("jsonld.date_no_timezone", article(dateModified="2026-05-07")) == []

    def test_offer_price_valid_until(self):
        offer = {"@type": "Offer", "price": "1", "priceCurrency": "EUR", "priceValidUntil": "soon"}
        assert only("jsonld.date", product(offers=offer))[0].path == "$.offers.priceValidUntil"


class TestIdsEmptyRetiredUnknown:
    def test_id_conflict(self):
        graph = {"@context": CTX, "@graph": [{"@type": "Organization", "@id": "#a", "name": "A"},
                                             {"@type": "Person", "@id": "#a", "name": "B"}]}  # fmt: skip
        (finding,) = only("jsonld.id_conflict", graph)
        assert finding.severity == "warning" and finding.path == "$.@graph[1].@id"
        first = {"@type": "Organization", "@id": "#a", "name": "A"}
        same = {"@context": CTX, "@graph": [first, {"@type": "Organization", "@id": "#a", "url": "https://e.com/"}]}
        assert only("jsonld.id_conflict", same) == []

    def test_id_dangling(self):
        data = article(publisher={"@id": "#org"})
        (finding,) = only("jsonld.id_dangling", data)
        assert finding.severity == "info" and finding.path == "$.publisher"
        org = {"@context": CTX, "@type": "Organization", "@id": "#org", "name": "A"}
        assert only("jsonld.id_dangling", [data, org]) == []

    def test_ids_span_the_blocks_of_a_page(self):
        org = {"@context": CTX, "@type": "Organization", "@id": "#org", "name": "A"}
        found = validate_blocks([json.dumps(article(publisher={"@id": "#org"})), org])
        assert "jsonld.id_dangling" not in ids(found)
        person = {"@context": CTX, "@type": "Person", "@id": "#org", "name": "B"}
        (conflict,) = [f for f in validate_blocks([org, person]) if f.rule_id == "jsonld.id_conflict"]
        assert conflict.detail["block"] == 1

    @pytest.mark.parametrize("value", ["", [], {}])
    def test_empty_value(self, value):
        (finding,) = only("jsonld.empty_value", product(color=value))
        assert finding.severity == "warning" and finding.path == "$.color"

    def test_empty_required_value_is_reported_once(self):
        assert ids(validate_jsonld(product(name=""))) == ["jsonld.required"]
        assert only("jsonld.empty_value", product(color=0)) == []

    @pytest.mark.parametrize("name", ["FAQPage", "HowTo"])
    def test_retired(self, name):
        data = {"@context": CTX, "@type": name, "name": "x"}
        found = only("jsonld.retired", data)
        assert found[0].severity == "warning" and "valid" in found[0].message
        assert all(f.severity != "error" for f in validate_jsonld(data) if f.rule_id != "jsonld.required")

    def test_not_retired(self):
        assert only("jsonld.retired", product()) == []

    def test_unknown_type(self):
        data = {"@context": CTX, "@type": "Course", "name": "Soup", "step": [{"@type": "HowToStep"}]}
        found = only("jsonld.unknown_type", data)
        assert [f.message.split(":")[0] for f in found] == ["Course"]  # nested types add no noise
        assert all(f.severity == "info" for f in found)
        assert only("jsonld.unknown_type", product()) == []

    def test_unknown_type_reported_once_per_top_level_type(self):
        data = {"@context": CTX, "@type": "ItemList", "x": [{"@type": "Thing"}, {"@type": "Thing"}]}
        assert len(only("jsonld.unknown_type", data)) == 1
        graph = {"@context": CTX, "@graph": [{"@type": "Course", "name": "a"}, {"@type": "Course", "name": "b"}]}
        assert len(only("jsonld.unknown_type", graph)) == 1


class TestSpecialistRegressions:
    """Cases the structured-data review found."""

    def test_unicode_digit_position_is_a_finding_not_a_crash(self):
        assert only("jsonld.required", crumbs(crumb("²")))[0].path == "$.itemListElement[0].position"

    def test_typed_references_are_not_checked_for_properties(self):
        data = article(author={"@type": "Person", "@id": "#jane"}, offers={"@type": "Offer", "@id": "#o"})
        assert only("jsonld.required", data) == []
        assert {f.path for f in only("jsonld.id_dangling", data)} == {"$.author", "$.offers"}

    def test_typed_reference_with_a_disjoint_type_conflicts(self):
        org = {"@context": CTX, "@type": "Organization", "@id": "#a", "name": "A"}
        assert only("jsonld.id_conflict", [org, article(author={"@type": "Person", "@id": "#a"})])

    def test_overlapping_types_are_one_entity(self):
        first = {"@context": CTX, "@type": ["Organization", "LocalBusiness"], "@id": "#a", "name": "A"}
        second = {"@context": CTX, "@type": "Organization", "@id": "#a", "url": "https://e.com/"}
        assert only("jsonld.id_conflict", [first, second]) == []

    def test_faq_properties_are_warnings(self):
        data = {"@context": CTX, "@type": "FAQPage", "mainEntity": [{"@type": "Question", "name": "q"}]}
        found = only("jsonld.required", data)
        assert found and all(f.severity == "warning" for f in found)

    def test_brand_name_is_recommended(self):
        brand = {"@type": "Brand", "logo": "https://e.com/l.png"}
        assert [f.severity for f in validate_jsonld(product(brand=brand))] == ["info"]

    def test_python_dates(self):
        assert only("jsonld.date", article(datePublished=datetime.date(2026, 5, 7))) == []
        (finding,) = only("jsonld.date", article(datePublished=datetime.datetime(2026, 5, 7, 8, 0)))
        assert "isoformat" in finding.message

    def test_empty_graph_and_oversized_text(self):
        assert only("jsonld.shape", {"@context": CTX, "@graph": []})
        assert ids(validate_jsonld(" " * 1_000_001)) == ["jsonld.too_deep"]

    @pytest.mark.parametrize("context", ["https://schema.org/docs/jsonldcontext.jsonld", "https://www.schema.org"])
    def test_more_context_forms(self, context):
        assert only("jsonld.context", product(**{"@context": context})) == []


class TestLimits:
    def _nested(self, depth: int) -> dict:
        data: dict = {"@type": "Thing"}
        for _ in range(depth):
            data = {"@type": "Thing", "x": data}
        return {"@context": CTX, **data}

    def test_too_deep(self):
        (finding,) = only("jsonld.too_deep", self._nested(MAX_DEPTH + 5))
        assert finding.severity == "warning" and "deeper" in finding.message
        assert only("jsonld.too_deep", self._nested(MAX_DEPTH - 2)) == []

    def test_too_many_nodes(self):
        data = {"@context": CTX, "@type": "ItemList", "x": [{"a": 1}] * (MAX_NODES + 10)}
        (finding,) = only("jsonld.too_deep", data)
        assert "objects" in finding.message

    def test_json_nested_beyond_the_parser(self):
        # Up to Python 3.14 json.loads() stops with RecursionError; 3.15 reads it and the walk stops at MAX_DEPTH.
        n = 100_000
        text = '{"@context": "https://schema.org", "@type": "Product", "a": ' + '{"b": ' * n + "1" + "}" * n + "}"
        assert "jsonld.too_deep" in ids(validate_jsonld(text))

    def test_never_fetches_anything(self, monkeypatch):
        def refuse(*args, **kwargs):
            raise AssertionError("the validator made a network call")

        monkeypatch.setattr(socket, "create_connection", refuse)
        monkeypatch.setattr(socket, "getaddrinfo", refuse)
        monkeypatch.setattr(urllib.request, "urlopen", refuse)
        data = product(**{"@context": "https://evil.example/context.jsonld", "image": "https://evil.example/x"})
        assert ids(validate_jsonld(data)) == ["jsonld.context"]


class _ProfileObject:
    """Every attribute the free profiles read, and both hooks."""

    title = headline = name = "Brass lamp"
    full_name = "Jane Doe"
    meta_description = "A lamp made of brass."
    og_image = "/media/lamp.png"
    date_published = datetime.datetime(2026, 5, 7, 8, 0, tzinfo=datetime.UTC)
    updated_at = datetime.datetime(2026, 5, 8, 8, 0, tzinfo=datetime.UTC)
    author_name = "Jane Doe"
    sku = "L1"
    brand = "Acme"
    price = "9.50"
    currency = "EUR"
    availability = "https://schema.org/InStock"
    breadcrumbs = [("Home", "/"), ("Lamps", "/lamps/"), ("Brass lamp", "/lamps/brass/")]
    faqs = [("Is it brass?", "Yes.")]

    def get_absolute_url(self):
        return "/lamps/brass/"

    def get_schema_data(self, key, context):
        return {
            "Organization": {"logo": "https://www.example.com/logo.png"},
            "Article": {"author": {"@type": "Person", "name": "Jane Doe", "url": "https://www.example.com/jane/"}},
        }.get(key, {})


class TestFreeProfiles:
    @pytest.mark.parametrize("key", ["WebPage", "WebSite", "Organization", "Person", "BreadcrumbList", "Article",
                                     "FAQPage", "Product"])  # fmt: skip
    def test_output_of_a_fully_populated_object_validates_clean(self, key, settings):
        settings.SEO_SUITE = {
            **settings.SEO_SUITE,
            "CANONICAL_DOMAIN": HOST,
            "DEFAULTS": {**settings.SEO_SUITE.get("DEFAULTS", {}), "og": {"site_name": "Example"}},
        }
        (block,) = build_profiles([key], _ProfileObject(), Context(path="/lamps/brass/"))
        found = validate_jsonld(block)
        expected = ["jsonld.retired"] if key == "FAQPage" else []
        assert ids(found) == expected, found

    def test_without_a_domain_urls_are_relative_and_reported(self):
        (block,) = build_profiles(["Product"], _ProfileObject(), Context(path="/"))
        assert "jsonld.url" in ids(validate_jsonld(block))


class TestExtensionAttributes:
    def test_profile_attributes_merge_over_the_table(self):
        class Trip(SchemaProfile):
            key = "test:Trip"
            type_name = "TouristTrip"
            jsonld_required = ("name", ("recipeIngredient", "ingredients"))
            jsonld_url_fields = "image"
            jsonld_date_fields = ("datePublished",)

            def build(self, obj, context):
                return None

        before = type_table()
        schema_registry.register(Trip())
        try:
            spec = type_table()["TouristTrip"]
            assert spec.url == frozenset({"image"}) and spec.recommended == ()
            data = {"@context": CTX, "@type": "TouristTrip", "image": "/soup.png", "datePublished": "today"}
            assert sorted(ids(validate_jsonld(data))) == ["jsonld.date", "jsonld.required", "jsonld.required",
                                                         "jsonld.url"]  # fmt: skip
        finally:
            schema_registry.unregister("test:Trip")
        assert type_table() == before and "TouristTrip" not in type_table()

    def test_overriding_a_built_in_type(self):
        class StrictWebPage(SchemaProfile):
            key = "test:StrictWebPage"
            type_name = "WebPage"
            jsonld_required = ("name",)

            def build(self, obj, context):
                return None

        schema_registry.register(StrictWebPage())
        try:
            assert type_table()["WebPage"].recommended == TYPES["WebPage"].recommended
            assert ids(validate_jsonld({"@context": CTX, "@type": "WebPage", "url": "https://e.com/"})) == [
                "jsonld.required", "jsonld.recommended",
            ]  # fmt: skip
        finally:
            schema_registry.unregister("test:StrictWebPage")


class TestAssertValidJsonLd:
    HTML = '<html><head><script type="application/ld+json">{}</script></head><body></body></html>'

    def test_accepts_dict_list_json_and_html(self):
        assert assert_valid_jsonld(product()) == []
        assert assert_valid_jsonld([product(), article()]) == []
        assert assert_valid_jsonld(json.dumps(product())) == []
        assert assert_valid_jsonld(self.HTML.format(json.dumps(product()))) == []
        assert assert_valid_jsonld("<html><head></head></html>", allow_empty=True) == []
        assert assert_valid_jsonld("\ufeff" + json.dumps(product())) == []

    def test_no_json_ld_fails_unless_allowed(self):
        with pytest.raises(AssertionError, match="no JSON-LD"):
            assert_valid_jsonld("<html><head><title>x</title></head></html>")

    def test_failure_lists_rule_ids_and_paths(self):
        data = product(offers={"@type": "Offer", "price": "1"})
        with pytest.raises(AssertionError) as info:
            assert_valid_jsonld(self.HTML.format(json.dumps(data)))
        text = str(info.value)
        assert "jsonld.required" in text and "$.offers.priceCurrency" in text and "block 1" in text

    def test_fail_on(self):
        data = product(sku=None)
        del data["sku"]
        assert ids(assert_valid_jsonld(data)) == ["jsonld.recommended"]
        assert_valid_jsonld(data, fail_on="warning")
        with pytest.raises(AssertionError, match="jsonld.recommended"):
            assert_valid_jsonld(data, fail_on="info")
        with pytest.raises(ValueError):
            assert_valid_jsonld(data, fail_on="fatal")
        with pytest.raises(TypeError):
            assert_valid_jsonld(42)

    def test_accepts_a_response(self):
        from django.http import HttpResponse

        assert_valid_jsonld(HttpResponse(self.HTML.format(json.dumps(article()))))
        with pytest.raises(AssertionError, match="jsonld.syntax"):
            assert_valid_jsonld(HttpResponse(self.HTML.format("{broken")))

    @pytest.mark.django_db
    def test_with_the_test_client(self, client):
        response = client.get("/robots.txt")  # any response without JSON-LD
        assert assert_valid_jsonld(response, allow_empty=True) == []

    def test_module_does_not_import_pytest(self):
        import seo_suite.testing as module

        assert "pytest" not in vars(module)


# -- seo_check -----------------------------------------------------------------------
def broken_serializer(data):
    return '{"@context": "https://schema.org", "@type": '


def script(data) -> str:
    text = data if isinstance(data, str) else json.dumps(data)
    return f'<script type="application/ld+json">{text}</script>'


@pytest.mark.django_db
class TestSeoCheckRules:
    def test_render_mode_reports_findings_with_url_and_path(self):
        with check_settings():
            bad, good = Spec(extra=script(product(image="/a.png"))), Spec(extra=script(product()))
            pages(sitemap={"/bad/": bad, "/good/": good})
            found = findings("--select", "jsonld")
        assert [(f["rule"], f["url"], f["path"]) for f in found] == [
            ("jsonld.url", f"https://{HOST}/bad/", "$.image"),
        ]
        assert found[0]["severity"] == "error"

    def test_syntax_in_a_served_page_and_page_ids(self):
        org = {"@context": CTX, "@type": "Organization", "@id": "#org", "name": "A"}
        with check_settings():
            extra = script("{nope") + script(article(publisher={"@id": "#org"})) + script(org)
            pages(sitemap={"/a/": Spec(extra=extra)})
            found = findings("--select", "jsonld")
        rules = [f["rule"] for f in found]
        assert "jsonld.syntax" in rules and "jsonld.id_dangling" not in rules

    def test_non_200_pages_are_skipped(self):
        with check_settings():
            pages(sitemap={"/gone/": Spec(status=404, extra=script("{nope"))})
            assert findings("--select", "jsonld") == []

    def test_one_rule_selected_and_severity_overridden(self):
        data = article(dateModified="2026-05-07T08:00", image="/a.png")
        with check_settings(CHECKS={"RULES": {"jsonld.url": "warning"}}):
            pages(sitemap={"/a/": Spec(extra=script(data))})
            assert [f["rule"] for f in findings("--select", "jsonld.date_no_timezone")] == ["jsonld.date_no_timezone"]
            (url,) = findings("--select", "jsonld.url")
        assert url["severity"] == "warning"

    def test_resolve_mode_reads_the_serialised_metadata(self, settings):
        defaults = {**settings.SEO_SUITE.get("DEFAULTS", {})}
        with check_settings(DEFAULT_SCHEMA_PROFILES=["WebSite"], DEFAULTS=defaults):
            pages(sitemap={"/a/": Spec()})
            found = findings("--mode", "resolve", "--select", "jsonld")
        assert [(f["rule"], f["path"]) for f in found] == [("jsonld.required", "$.name")]

    def test_resolve_mode_catches_a_broken_serializer(self):
        with check_settings(DEFAULT_SCHEMA_PROFILES=["WebPage"],
                            JSONLD_SERIALIZER="tests.test_jsonld_validation.broken_serializer"):  # fmt: skip
            pages(sitemap={"/a/": Spec()})
            found = findings("--mode", "resolve", "--select", "jsonld")
        assert [f["rule"] for f in found] == ["jsonld.syntax"]

    def test_list_rules_names_every_jsonld_rule(self):
        import io

        from django.core.management import call_command

        from seo_suite.management.commands.seo_check import Command

        out = io.StringIO()
        call_command(Command(), "--list-rules", stdout=out)
        listed = {line.split()[0] for line in out.getvalue().splitlines() if line.strip()}
        assert set(RULES) <= listed


# -- admin ---------------------------------------------------------------------------
ADMINS = [
    pytest.param("seopath", marks=pytest.mark.skipif(not SEOPATH, reason="seopath not installed")),
    pytest.param("seoobject", marks=pytest.mark.skipif(not SEOOBJECT, reason="seoobject not installed")),
]


@pytest.fixture
def admin_client(django_user_model):
    user = django_user_model.objects.create_superuser("admin", "admin@example.com", "pw")
    client = Client()
    client.force_login(user)
    return client


def _row(kind: str, extra_jsonld):
    if kind == "seopath":
        from seo_suite.contrib.seopath.models import SeoPath

        row = SeoPath.objects.create(path="/a/", title="T", extra_jsonld=extra_jsonld)
        return row, f"/admin/seo_suite_seopath/seopath/{row.pk}/change/", {"path": "/a/"}
    from django.contrib.contenttypes.models import ContentType

    from seo_suite.contrib.seoobject.models import SeoObject

    content_type = ContentType.objects.get_for_model(ContentType)
    row = SeoObject.objects.create(content_type=content_type, object_id=1, title="T", extra_jsonld=extra_jsonld)
    return row, f"/admin/seo_suite_seoobject/seoobject/{row.pk}/change/", {
        "content_type": str(content_type.pk), "object_id": "1"}  # fmt: skip


def _post(client, url, base, extra_jsonld, title="T"):
    data = {**base, "site_id": "", "language": "", "title": title, "description": "", "keywords": "",
            "canonical": "", "og_image": "", "extra_jsonld": json.dumps(extra_jsonld)}  # fmt: skip
    with override_settings(ROOT_URLCONF="tests.urls"):
        response = client.post(url, data, follow=True)
    return response, [str(m) for m in response.context["messages"]] if response.context else []


def _fields(row) -> dict:
    return {f.attname: getattr(row, f.attname) for f in row._meta.concrete_fields}


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ADMINS)
class TestAdmin:
    def test_relative_url_in_extra_jsonld_blocks_save(self, kind, admin_client):
        row, url, base = _row(kind, [])
        response, _messages = _post(admin_client, url, base, [product(image="/a.png")])
        assert response.redirect_chain == []
        assert "jsonld.url" in response.content.decode() and "$.image" in response.content.decode()
        row.refresh_from_db()
        assert row.extra_jsonld == []

    @pytest.mark.parametrize("bad", [{"@type": "Thing"}, [1], [{"name": "no type"}]])
    def test_structural_errors_block_save(self, kind, admin_client, bad):
        row, url, base = _row(kind, [])
        response, _messages = _post(admin_client, url, base, bad)
        assert response.redirect_chain == []
        row.refresh_from_db()
        assert row.extra_jsonld == []

    def test_missing_required_property_saves_with_a_warning(self, kind, admin_client):
        row, url, base = _row(kind, [])
        value = [{"@context": CTX, "@type": "Product", "name": "Lamp"}]
        response, messages = _post(admin_client, url, base, value)
        assert response.redirect_chain
        row.refresh_from_db()
        assert row.extra_jsonld == value
        assert any("jsonld.required" in m and "$.offers" in m for m in messages)

    def test_retired_type_saves_with_a_warning(self, kind, admin_client):
        row, url, base = _row(kind, [])
        value = [{"@context": CTX, "@type": "HowTo", "name": "Boil"}]
        _response, messages = _post(admin_client, url, base, value)
        row.refresh_from_db()
        assert row.extra_jsonld == value and any("jsonld.retired" in m for m in messages)

    def test_valid_existing_data_saves_exactly_as_before(self, kind, admin_client):
        """Install changes nothing: valid data (or none) saves as before, with no new message."""
        for value in ([], [product()], [article(), crumbs(crumb(1), crumb(2, "Lamps", None))]):
            row, url, base = _row(kind, value)
            before = _fields(row)
            response, messages = _post(admin_client, url, base, value)
            assert response.redirect_chain and not [m for m in messages if "structured data" in m]
            row.refresh_from_db()
            assert _fields(row) == before
            row.delete()

    def test_an_unchanged_legacy_problem_does_not_block_other_edits(self, kind, admin_client):
        legacy = [product(image="/a.png")]
        row, url, base = _row(kind, legacy)
        response, messages = _post(admin_client, url, base, legacy, title="New title")
        assert response.redirect_chain
        row.refresh_from_db()
        assert row.title == "New title" and row.extra_jsonld == legacy
        assert any("jsonld.url" in m for m in messages)

    def test_add_view(self, kind, admin_client):
        _row_obj, url, base = _row(kind, [])
        _row_obj.delete()
        add = url.rsplit("/", 3)[0] + "/add/"
        response, _messages = _post(admin_client, add, base, [product(image="/a.png")])
        assert response.redirect_chain == [] and "jsonld.url" in response.content.decode()
        response, messages = _post(admin_client, add, base, [{"@context": CTX, "@type": "Product", "name": "x"}])
        assert response.redirect_chain and any("jsonld.required" in m for m in messages)

    def test_string_items_block_and_empty_items_are_skipped(self, kind, admin_client):
        row, url, base = _row(kind, [])
        response, _messages = _post(admin_client, url, base, [json.dumps(product())])
        assert response.redirect_chain == [] and "not JSON text" in response.content.decode()
        response, messages = _post(admin_client, url, base, [None, {}, product()])
        assert response.redirect_chain and not [m for m in messages if "structured data" in m]

    def test_an_old_problem_in_another_item_does_not_block(self, kind, admin_client):
        legacy = [product(image="/a.png")]
        row, url, base = _row(kind, legacy)
        response, messages = _post(admin_client, url, base, [*legacy, article()])
        assert response.redirect_chain and any("jsonld.url" in m for m in messages)
        response, _messages = _post(admin_client, url, base, [*legacy, article(image="/b.png")])
        assert response.redirect_chain == []

    def test_messages_are_escaped(self, kind, admin_client):
        row, url, base = _row(kind, [])
        value = [{"@context": CTX, "@type": "Product", "name": "x", "image": "<script>alert(1)</script>"}]
        response, _messages = _post(admin_client, url, base, value)
        html = response.content.decode()
        assert "<script>alert(1)</script>" not in html and "&lt;script&gt;alert(1)" in html


class TestNeverRaises:
    """Review regressions: odd Python input and broken extensions give findings, never exceptions."""

    @staticmethod
    def _cyclic():
        loop: list = []
        loop.append(loop)
        return loop

    @staticmethod
    def _deep():
        value: list = []
        for _ in range(200_000):
            value = [value]
        return value

    @pytest.mark.parametrize("key", [1, None, True, 1.5, ("a", "b")])
    def test_non_str_keys(self, key):
        found = validate_jsonld(
            product(**{"offers": {"@type": "Offer", "price": "1", "priceCurrency": "EUR", key: ""}})
        )
        assert all(isinstance(f.path, str) for f in found)
        assert validate_jsonld({**product(), key: "x"}) == []

    @pytest.mark.parametrize("field", ["@type", "@context", "datePublished"])
    @pytest.mark.parametrize("make", ["huge", "cyclic", "deep", "nan"])
    def test_odd_values(self, field, make):
        value = {"huge": 10**5000, "cyclic": self._cyclic(), "deep": self._deep(), "nan": float("nan")}[make]
        found = validate_jsonld(article(**{field: value}))
        assert all(f.rule_id in RULES for f in found)

    def test_long_digit_position_in_json_text(self):
        text = json.dumps(crumbs({"@type": "ListItem", "position": "1" * 5000, "name": "x"}))
        assert only("jsonld.required", text)[0].path == "$.itemListElement[0].position"

    @pytest.mark.parametrize(
        "attributes",
        [{"jsonld_required": 5}, {"jsonld_required": ("name", [""])}, {"jsonld_url_fields": (("a", "b"),)},
         {"type_name": ["x"], "jsonld_required": ("name",)}],
    )  # fmt: skip
    def test_a_broken_profile_does_not_break_validation(self, attributes, caplog):
        body = {"key": "test:Broken", "type_name": "Product", "build": lambda self, obj, context: None}
        broken = type("Broken", (SchemaProfile,), {**body, **attributes})
        schema_registry.register(broken())
        try:
            assert validate_jsonld(product()) == []
            assert "unusable jsonld_" in caplog.text
        finally:
            schema_registry.unregister("test:Broken")

    def test_list_alternatives_from_an_extension(self):
        profile = type("Alt", (SchemaProfile,), {"key": "test:Alt", "type_name": "TouristTrip",
                                                 "jsonld_required": (["name", "alternateName"],),
                                                 "build": lambda self, obj, context: None})  # fmt: skip
        schema_registry.register(profile())
        try:
            assert only("jsonld.required", {"@context": CTX, "@type": "TouristTrip", "alternateName": "x"}) == []
        finally:
            schema_registry.unregister("test:Alt")

    def test_an_extension_can_describe_an_alias(self):
        profile = type("News", (SchemaProfile,), {"key": "test:News", "type_name": "NewsArticle",
                                                  "jsonld_required": ("headline",),
                                                  "build": lambda self, obj, context: None})  # fmt: skip
        schema_registry.register(profile())
        try:
            assert only("jsonld.required", {"@context": CTX, "@type": "NewsArticle"})[0].path == "$.headline"
        finally:
            schema_registry.unregister("test:News")

    def test_type_table_is_read_only(self):
        with pytest.raises(TypeError):
            type_table()["X"] = TYPES["Brand"]

    def test_a_request_does_not_import_the_validator(self):
        import subprocess
        import sys

        code = ("import django, sys; django.setup(); from django.test import Client; Client().get('/'); "
                "print('seo_suite.schema.validation' in sys.modules)")  # fmt: skip
        env = {**__import__("os").environ, "DJANGO_SETTINGS_MODULE": "tests.settings_test"}
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False, env=env)
        assert result.stdout.strip().endswith("False"), result.stderr[-2000:]


@pytest.mark.django_db
def test_a_raising_validator_is_reported_once_per_page(monkeypatch):
    from seo_suite.schema import validation

    def boom(blocks):
        raise RuntimeError("validator bug")

    monkeypatch.setattr(validation, "validate_blocks", boom)
    with check_settings():
        pages(sitemap={"/a/": Spec(extra=script(product()))})
        found = findings("--select", "jsonld")
    assert [f["rule"] for f in found] == ["internal.rule_failed"]
