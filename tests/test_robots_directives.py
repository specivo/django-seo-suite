"""Structured robots directives: parser, serialiser, combining, wiring, form field, checks."""

import logging
import pickle
import types
from datetime import UTC, datetime, timedelta, timezone

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from django.http import HttpResponse
from django.test import Client, RequestFactory, override_settings

from seo_suite import checks as seo_checks
from seo_suite import extension
from seo_suite.forms import RobotsDirectivesField
from seo_suite.guard import GUARD_DIRECTIVES, GUARD_ROBOTS
from seo_suite.metadata import UNSET, SeoMetadata
from seo_suite.middleware import RobotsTagMiddleware
from seo_suite.providers import Context
from seo_suite.providers.view_mixin import SeoViewMixin
from seo_suite.resolver import Resolver
from seo_suite.robots import _INEFFECTIVE as INEFFECTIVE
from seo_suite.robots import RobotsDirectives, _parse_cached, is_noindex
from seo_suite.sitemaps import SeoSitemap

rf = RequestFactory()
R = RobotsDirectives


# ---- parser ---------------------------------------------------------------------

PARSE_CASES = [
    # (input, attributes expected, serialised)
    ("index,follow", {"index": True, "follow": True}, "index, follow"),
    ("noindex", {"index": False}, "noindex"),
    ("nofollow", {"follow": False}, "nofollow"),
    ("none", {"index": False, "follow": False}, "noindex, nofollow"),
    ("all", {"index": True, "follow": True}, "index, follow"),
    ("nosnippet", {"nosnippet": True}, "nosnippet"),
    ("indexifembedded, noindex", {"index": False, "indexifembedded": True}, "noindex, indexifembedded"),
    ("max-snippet:50", {"max_snippet": 50}, "max-snippet:50"),
    ("max-snippet:-1", {"max_snippet": -1}, "max-snippet:-1"),
    ("max-snippet:0", {"max_snippet": 0}, "max-snippet:0"),
    ("max-image-preview:large", {"max_image_preview": "large"}, "max-image-preview:large"),
    ("max-image-preview:None", {"max_image_preview": "none"}, "max-image-preview:none"),
    ("max-video-preview:-1", {"max_video_preview": -1}, "max-video-preview:-1"),
    ("notranslate", {"notranslate": True}, "notranslate"),
    ("noimageindex", {"noimageindex": True}, "noimageindex"),
    ("NoIndex , follow", {"index": False, "follow": True}, "noindex, follow"),
    ("  ", {}, ""),
    (",,noindex,,", {"index": False}, "noindex"),
    # conflicts: the more restrictive value wins
    ("index, noindex", {"index": False}, "noindex"),
    ("noindex, index", {"index": False}, "noindex"),
    ("all, nofollow", {"index": True, "follow": False}, "index, nofollow"),
    ("max-snippet:50, max-snippet:10", {"max_snippet": 10}, "max-snippet:10"),
    ("max-snippet:-1, max-snippet:200", {"max_snippet": 200}, "max-snippet:200"),
    ("max-snippet:0, max-snippet:-1", {"max_snippet": 0}, "max-snippet:0"),
    ("max-video-preview:-1, max-video-preview:30", {"max_video_preview": 30}, "max-video-preview:30"),
    (
        "max-image-preview:large, max-image-preview:standard",
        {"max_image_preview": "standard"},
        "max-image-preview:standard",
    ),
    ("max-image-preview:none, max-image-preview:large", {"max_image_preview": "none"}, "max-image-preview:none"),
    ("nosnippet, nosnippet", {"nosnippet": True}, "nosnippet"),
]


class TestParse:
    @pytest.mark.parametrize(("text", "attrs", "serialised"), PARSE_CASES)
    def test_table(self, text, attrs, serialised):
        directives = R.parse(text)
        assert directives == R(**attrs)
        assert str(directives) == serialised

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("unavailable_after: 2026-09-21", datetime(2026, 9, 21, tzinfo=UTC)),
            (
                "unavailable_after: 2026-09-21T15:00:00+02:00",
                datetime(2026, 9, 21, 15, tzinfo=timezone(timedelta(hours=2))),
            ),
            ("unavailable_after:2026-09-21T15:00:00Z", datetime(2026, 9, 21, 15, tzinfo=UTC)),
            # RFC 822 / RFC 2822, with and without a weekday
            ("unavailable_after: 25 Jun 2010 15:00:00 PST", datetime(2010, 6, 25, 23, tzinfo=UTC)),
            ("unavailable_after: Fri, 25 Jun 2010 15:00:00 GMT", datetime(2010, 6, 25, 15, tzinfo=UTC)),
            # RFC 850
            ("unavailable_after: Friday, 25-Jun-10 15:00:00 GMT", datetime(2010, 6, 25, 15, tzinfo=UTC)),
        ],
    )
    def test_unavailable_after_formats(self, text, expected):
        assert R.parse(text).unavailable_after == expected
        assert R.parse(f"noindex, {text}, nofollow") == R(index=False, follow=False, unavailable_after=expected)

    def test_unavailable_after_written_as_iso_8601(self):
        assert str(R.parse("unavailable_after: 25 Jun 2010 15:00:00 GMT")) == (
            "unavailable_after: 2010-06-25T15:00:00+00:00"
        )

    def test_two_dates_give_the_earlier(self):
        directives = R.parse("unavailable_after: 2030-01-01, unavailable_after: Fri, 25 Jun 2010 15:00:00 GMT")
        assert directives.unavailable_after == datetime(2010, 6, 25, 15, tzinfo=UTC)

    @pytest.mark.parametrize(
        "token",
        [
            "max-snippet:abc",
            "max-snippet:-2",
            "max-snippet:",
            "max-image-preview:huge",
            "max-video-preview:1.5",
            "unavailable_after: someday",
            "unavailable_after:Friday",
            "noindex:yes",
        ],
    )
    def test_malformed_values_are_kept_in_extras(self, token, caplog):
        _parse_cached.cache_clear()  # the DEBUG line is logged once per distinct value
        with caplog.at_level(logging.DEBUG, logger="seo_suite"):
            directives = R.parse(f"noindex, {token}")
        assert directives.index is False
        assert len(directives.extras) == 1
        assert directives.extras[0].split(":")[0] == token.split(":")[0]
        assert "Malformed robots directive" in caplog.text
        with pytest.raises(ValidationError):
            directives.validate()

    def test_unknown_and_ineffective_tokens(self):
        directives = R.parse("noarchive, NOCACHE, foo-bar, noindex")
        assert directives.extras == ("noarchive", "nocache", "foo-bar")
        assert directives.ineffective == ("noarchive", "nocache")
        assert directives.unknown == ("foo-bar",)
        directives.validate()  # well-formed: no error
        assert str(directives) == "noindex, noarchive, nocache, foo-bar"

    def test_non_ascii_is_kept_but_invalid(self):
        directives = R.parse("noindex, Ünïcode")
        assert directives.extras == ("ünïcode",)
        assert str(directives) == "noindex, ünïcode"
        with pytest.raises(ValidationError):
            directives.validate()

    def test_control_characters_are_dropped(self):
        assert R.parse("noindex, evil\r\nX-Header: 1") == R(index=False)

    def test_extras_deduplicated_in_input_order(self):
        assert R.parse("b, a, b, A").extras == ("b", "a")

    def test_parse_never_raises(self):
        for text in ["::::", ":", "unavailable_after:", "max-snippet:99999999999999999999", "\x00", ",", "a:b:c"]:
            R.parse(text)

    def test_validate_reports_one_message_per_token(self):
        with pytest.raises(ValidationError) as info:
            R.parse("max-snippet:x, max-video-preview:y, ok").validate()
        assert len(info.value.messages) == 2


# ---- round trip, constructors, combining ---------------------------------------

ROUND_TRIP = [
    R(),
    R(index=True),
    R(index=False, follow=False),
    R(nosnippet=True, noimageindex=True, notranslate=True, indexifembedded=True),
    R(max_snippet=-1, max_image_preview="none", max_video_preview=0),
    R(max_snippet=160, max_image_preview="large", max_video_preview=-1),
    R(unavailable_after=datetime(2027, 1, 2, 3, 4, 5, tzinfo=UTC)),
    R(unavailable_after=datetime(2027, 1, 2, 3, 4, 5, 600, tzinfo=timezone(timedelta(hours=-5)))),
    R(index=False, extras=("noarchive", "custom:value with spaces")),
    R(
        index=True,
        follow=False,
        nosnippet=True,
        max_snippet=0,
        max_image_preview="standard",
        unavailable_after=datetime(2030, 12, 31, tzinfo=UTC),
        extras=("nocache",),
    ),
]


class TestRoundTrip:
    @pytest.mark.parametrize("directives", ROUND_TRIP)
    @pytest.mark.parametrize("compact", [False, True])
    def test_parse_serialise(self, directives, compact):
        assert R.parse(directives.serialise(compact=compact)) == directives

    def test_compact_form(self):
        assert R(index=False, max_snippet=50).serialise(compact=True) == "noindex,max-snippet:50"


class TestConstructors:
    def test_from_value(self):
        directives = R(index=False)
        assert R.from_value(directives) is directives
        assert R.from_value("noindex") == directives
        assert R.from_value(None) == R()
        assert R.from_value("") == R()

    @pytest.mark.parametrize(
        ("data", "expected"),
        [
            ({"index": False, "follow": True}, R(index=False, follow=True)),
            ({"noindex": True, "max-snippet": 50}, R(index=False, max_snippet=50)),
            ({"max_snippet": 50, "max_image_preview": "large"}, R(max_snippet=50, max_image_preview="large")),
            ({"nosnippet": True, "notranslate": False, "max_video_preview": None}, R(nosnippet=True)),
            (
                {"unavailable_after": datetime(2027, 1, 1, tzinfo=UTC)},
                R(unavailable_after=datetime(2027, 1, 1, tzinfo=UTC)),
            ),
            ({"extras": ["noarchive"], "index": True}, R(index=True, extras=("noarchive",))),
            ({"extras": "noarchive"}, R(extras=("noarchive",))),
        ],
    )
    def test_from_dict(self, data, expected):
        assert R.from_value(data) == expected

    def test_bad_dict_values_end_in_extras(self):
        directives = R.from_value({"index": "yes", "max_snippet": "abc"})
        assert directives.extras == ("index:yes", "max-snippet:abc")
        with pytest.raises(ValidationError):
            directives.validate()

    def test_unsupported_type(self):
        with pytest.raises(TypeError):
            R.from_value(42)

    @pytest.mark.parametrize(
        ("kwargs", "error"),
        [
            ({"index": "no"}, TypeError),
            ({"nosnippet": None}, TypeError),
            ({"max_snippet": -2}, ValueError),
            ({"max_snippet": True}, ValueError),
            ({"max_video_preview": "5"}, ValueError),
            ({"max_image_preview": "huge"}, ValueError),
            ({"unavailable_after": "2027-01-01"}, TypeError),
            ({"extras": ("noindex",)}, ValueError),
            ({"extras": ("max-snippet:5",)}, ValueError),
        ],
    )
    def test_typed_constructor_checks_types(self, kwargs, error):
        with pytest.raises(error):
            R(**kwargs)

    def test_naive_datetime_is_utc(self):
        assert R(unavailable_after=datetime(2027, 1, 1)).unavailable_after == datetime(2027, 1, 1, tzinfo=UTC)

    def test_immutable_and_hashable(self):
        directives = R(index=False)
        with pytest.raises(AttributeError):
            directives.index = True
        assert {directives, R.parse("noindex")} == {directives}
        assert pickle.loads(pickle.dumps(directives)) == directives

    def test_bool(self):
        assert not R()
        assert R(nosnippet=True)
        assert R(extras=("noarchive",))


class TestCombine:
    def test_or_is_restrictive(self):
        defaults = R.from_value("index, follow, max-snippet:-1")
        assert defaults | R(index=False) == R(index=False, follow=True, max_snippet=-1)
        assert defaults | "max-snippet:20" == R(index=True, follow=True, max_snippet=20)
        assert "nosnippet" | R(index=False) == R(index=False, nosnippet=True)
        assert R(extras=("a",)) | {"extras": ["b", "a"]} == R(extras=("a", "b"))

    def test_or_with_unsupported_type(self):
        with pytest.raises(TypeError):
            R() | 5  # noqa: B018


class TestIsNoindex:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("noindex", True),
            ("none", True),
            ("NoIndex , follow", True),
            ("index, noindex", True),
            (R(index=False), True),
            ({"index": False}, True),
            ({"noindex": True}, True),
            ("index,follow", False),
            ("nofollow", False),
            ("noindex:yes", False),
            ("", False),
            (None, False),
            (UNSET, False),
            (42, False),
            (R(), False),
        ],
    )
    def test_values(self, value, expected):
        assert is_noindex(value) is expected

    def test_public_names(self):
        assert extension.RobotsDirectives is RobotsDirectives
        assert extension.is_noindex is is_noindex
        assert {"RobotsDirectives", "is_noindex"} <= set(extension.__all__)


# ---- finalize, merge across the ladder ---------------------------------------


@pytest.fixture
def normalise_on(settings):
    """``ROBOTS_NORMALISE`` on: robots strings are written normalised (off by default)."""
    settings.SEO_SUITE = {**settings.SEO_SUITE, "ROBOTS_NORMALISE": True}


class TestFinalizeByDefault:
    """Off by default, a string is written exactly as stored: an upgrade changes no robots tag."""

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("index,follow", "index,follow"),
            ("NOINDEX,NOFOLLOW", "NOINDEX,NOFOLLOW"),
            ("noodp,noydir", "noodp,noydir"),
            ("  noarchive ,nosnippet  ", "  noarchive ,nosnippet  "),
            (" , ", " , "),
            ("", ""),
            ({"index": False}, "noindex"),
            (R(index=False, nosnippet=True), "noindex, nosnippet"),
            (UNSET, None),
            (None, None),
        ],
    )
    def test_strings_are_kept_and_structured_values_serialised(self, value, expected):
        assert SeoMetadata.partial(robots=value).finalize().robots == expected

    def test_receiver_string_is_kept_and_dict_serialised(self):
        from seo_suite.signals import seo_metadata_resolved

        values = iter(["NOINDEX,follow", {"nofollow": True}])

        def receiver(metadata, **kwargs):
            metadata.robots = next(values)

        seo_metadata_resolved.connect(receiver)
        try:
            assert Resolver().resolve(Context()).robots == "NOINDEX,follow"
            assert Resolver().resolve(Context()).robots == "nofollow"
        finally:
            seo_metadata_resolved.disconnect(receiver)

    def test_is_noindex_reads_the_raw_string(self):
        finalized = SeoMetadata.partial(robots="NOINDEX,follow").finalize()
        assert is_noindex(finalized.robots)
        assert finalized.robots_directives == R(index=False, follow=True)


@pytest.mark.usefixtures("normalise_on")
class TestFinalize:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("index,follow", "index, follow"),
            ("NOINDEX,NOFOLLOW", "noindex, nofollow"),
            ({"index": False}, "noindex"),
            (R(index=False, nosnippet=True), "noindex, nosnippet"),
            (UNSET, None),
            (None, None),
            ("", ""),
            (" , ", ""),
        ],
    )
    def test_robots_is_the_normalised_string(self, value, expected):
        finalized = SeoMetadata.partial(robots=value).finalize()
        assert finalized.robots == expected

    def test_robots_directives_property(self):
        finalized = SeoMetadata.partial(robots="noindex,max-snippet:5").finalize()
        assert finalized.robots_directives == R(index=False, max_snippet=5)
        assert SeoMetadata().finalize().robots_directives == R()
        assert "robots_directives" not in finalized.as_dict()

    def test_normalise_robots(self):
        finalized = SeoMetadata().finalize()
        finalized.robots = R(index=False)
        finalized.normalise_robots()
        assert finalized.robots == "noindex"
        finalized.robots = {"nofollow": True}
        finalized.normalise_robots()
        assert finalized.robots == "nofollow"

    def test_receiver_values_are_normalised_by_resolve(self):
        from seo_suite.signals import seo_metadata_resolved

        def receiver(metadata, **kwargs):
            metadata.robots = R(index=False) | "NOFOLLOW"

        seo_metadata_resolved.connect(receiver)
        try:
            finalized = Resolver().resolve(Context())
        finally:
            seo_metadata_resolved.disconnect(receiver)
        assert finalized.robots == "noindex, nofollow"

    def test_unsupported_type_is_dropped_and_logged(self, caplog):
        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            finalized = SeoMetadata.partial(robots=42).finalize()
        assert finalized.robots is None
        assert "unsupported type int" in caplog.text

    def test_pickle_keeps_shape(self):
        finalized = SeoMetadata.partial(robots="noindex").finalize()
        loaded = pickle.loads(pickle.dumps(finalized))
        assert loaded == finalized
        assert set(vars(loaded)) == set(vars(finalized))


class TestMergeLadder:
    """The whole value of the highest layer wins; RobotsDirectives and dicts work in every layer.

    With ``ROBOTS_NORMALISE`` on, so every form compares equal.
    """

    def _resolve(self, **context):
        return Resolver().resolve(Context(**context))

    @pytest.mark.parametrize("value", ["noindex,follow", {"index": False, "follow": True}, R(index=False, follow=True)])
    def test_global_defaults(self, value):
        with override_settings(SEO_SUITE={"ROBOTS_NORMALISE": True, "DEFAULTS": {"robots": value}}):
            assert self._resolve().robots == "noindex, follow"

    @pytest.mark.parametrize("value", ["nofollow", {"follow": False}, R(follow=False)])
    def test_site_defaults_replace_the_whole_value(self, value):
        conf = {
            "ROBOTS_NORMALISE": True,
            "DEFAULTS": {"robots": "index, follow, max-snippet:5"},
            "SITE_DEFAULTS": {None: {"robots": value}},
        }
        with override_settings(SEO_SUITE=conf):
            assert self._resolve().robots == "nofollow"

    @pytest.mark.parametrize(("value", "expected"), [("", ""), (None, None), (UNSET, "index, follow")])
    def test_empties_and_unset(self, value, expected):
        view = types.SimpleNamespace(get_seo_metadata=lambda context: SeoMetadata.partial(robots=value))
        with override_settings(SEO_SUITE={"ROBOTS_NORMALISE": True, "DEFAULTS": {"robots": "index,follow"}}):
            assert self._resolve(view=view).robots == expected

    def test_object_and_view_layers(self):
        obj = types.SimpleNamespace(get_seo_metadata=lambda context: SeoMetadata.partial(robots=R(index=False)))

        class View(SeoViewMixin):
            seo_robots = {"nofollow": True}

        with override_settings(SEO_SUITE={"ROBOTS_NORMALISE": True, "DEFAULTS": {"robots": "index,follow"}}):
            assert self._resolve(object=obj).robots == "noindex"
            assert self._resolve(object=obj, view=View()).robots == "nofollow"

    def test_explicit_combination(self):
        defaults = {"robots": "index, follow"}

        class View(SeoViewMixin):
            seo_robots = R.from_value(defaults["robots"]) | R(nosnippet=True)

        with override_settings(SEO_SUITE={"ROBOTS_NORMALISE": True, "DEFAULTS": defaults}):
            assert self._resolve(view=View()).robots == "index, follow, nosnippet"

    @pytest.mark.django_db
    def test_path_row(self):
        if not apps.is_installed("seo_suite.contrib.seopath"):
            pytest.skip("seopath not installed")
        from seo_suite.contrib.seopath.models import SeoPath

        SeoPath.objects.create(path="/robots-row/", robots="NOINDEX,follow")
        SeoPath.objects.create(path="/blank-row/", robots="", title="Blank")
        with override_settings(SEO_SUITE={"ROBOTS_NORMALISE": True, "DEFAULTS": {"robots": "index,follow"}}):
            assert self._resolve(path="/robots-row/").robots == "noindex, follow"
            assert self._resolve(path="/blank-row/").robots == "index, follow"  # blank = no opinion

    @pytest.mark.django_db
    def test_model_column(self):
        from tests.testapp.models import Product

        product = Product(name="p", seo_robots="noindex")
        with override_settings(SEO_SUITE={"ROBOTS_NORMALISE": True, "DEFAULTS": {"robots": "index,follow"}}):
            assert self._resolve(object=product).robots == "noindex"

    @pytest.mark.django_db
    def test_no_queries_added(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        counts = []
        for value in ("index,follow", R(index=False, max_snippet=5), {"noindex": True}):
            with override_settings(SEO_SUITE={"ROBOTS_NORMALISE": True, "DEFAULTS": {"robots": value}}):
                with CaptureQueriesContext(connection) as ctx:
                    self._resolve(path="/no-queries/")
            counts.append(len(ctx.captured_queries))
        assert counts == [counts[0]] * 3


@pytest.mark.django_db
class TestCachedEntries:
    def test_entry_from_before_normalisation_still_loads(self):
        from seo_suite.cache import cache_set, make_key

        conf = {"ROBOTS_NORMALISE": True, "CACHE_TTL": 300, "DEFAULTS": {"robots": "index,follow"}}
        with override_settings(SEO_SUITE=conf):
            context = Context(path="/old-entry/")
            key = make_key(context)
            old = Resolver().compute(context)
            # A 0.4.0 entry: same class and fields, robots stored as written.
            object.__getattribute__(old, "__dict__")["robots"] = "index,follow"
            cache_set(key, old)
            resolved = Resolver().resolve(Context(path="/old-entry/"))
        assert resolved.robots == "index, follow"


# ---- sitemap -------------------------------------------------------------------


class _Item:
    def __init__(self, url, robots):
        self.url, self.robots = url, robots

    def get_absolute_url(self):
        return self.url

    def get_seo_metadata(self, context=None):
        return SeoMetadata.partial(robots=self.robots)


@pytest.mark.django_db
class TestSitemap:
    def test_noindex_items_left_out(self):
        items = [
            _Item("/a/", "none"),
            _Item("/b/", "noindex"),
            _Item("/c/", "NoIndex , follow"),
            _Item("/d/", R(index=False)),
            _Item("/e/", {"noindex": True}),
            _Item("/kept/", "index, nofollow"),
        ]
        sitemap = type("_SM", (SeoSitemap,), {"items": lambda self: list(items)})()
        site = types.SimpleNamespace(domain="example.com", name="example.com")
        urls = sitemap.get_urls(site=site, protocol="https")
        assert [entry["location"] for entry in urls] == ["https://example.com/kept/"]


# ---- guard and header ----------------------------------------------------------


class TestGuardValues:
    def test_guard_constants_come_from_the_value_object(self):
        assert GUARD_DIRECTIVES == R(index=False, follow=False)
        assert GUARD_ROBOTS == "noindex, nofollow"
        assert is_noindex(GUARD_ROBOTS)

    @pytest.mark.parametrize(
        ("app_value", "expected"),
        [
            ("index, follow", "noindex, nofollow"),
            ("max-snippet:50", "noindex, nofollow, max-snippet:50"),
            ("nosnippet, noarchive", "noindex, nofollow, nosnippet, noarchive"),
            ("googlebot: noarchive", "noindex, nofollow"),
            ("unavailable_after: 2030-01-01", "noindex, nofollow, unavailable_after: 2030-01-01T00:00:00+00:00"),
        ],
    )
    def test_header_combines_with_the_restrictive_rule(self, app_value, expected):
        response = HttpResponse("x")
        response["X-Robots-Tag"] = app_value
        with override_settings(SEO_SUITE={"INDEXING_GUARD": True}):
            out = RobotsTagMiddleware(lambda request: response)(rf.get("/"))
        assert out["X-Robots-Tag"] == expected


# ---- form field ------------------------------------------------------------------


def _data(**values):
    """POST data for a form with one ``robots`` RobotsDirectivesField."""
    keys = [
        "index",
        "follow",
        "nosnippet",
        "noimageindex",
        "notranslate",
        "indexifembedded",
        "max_snippet",
        "max_image_preview",
        "max_video_preview",
        "unavailable_after",
        "other",
    ]
    data = {}
    for i, key in enumerate(keys):
        value = values.get(key, "")
        if value is True:
            value = "on"
        if value is not False and value != "":
            data[f"robots_{i}"] = str(value)
    return data


def _form(data, max_length=100):
    from django import forms

    class RobotsForm(forms.Form):
        robots = RobotsDirectivesField(max_length=max_length)

    return RobotsForm(data)


class TestFormField:
    def test_inherit_only_gives_empty(self):
        form = _form(_data())
        assert form.is_valid(), form.errors
        assert form.cleaned_data["robots"] == ""

    def test_index_only(self):
        form = _form(_data(index="1"))
        assert form.is_valid(), form.errors
        assert form.cleaned_data["robots"] == "index"

    @override_settings(TIME_ZONE="UTC")
    def test_every_control(self):
        data = _data(
            index="0",
            follow="1",
            nosnippet=True,
            noimageindex=True,
            max_snippet="-1",
            max_image_preview="standard",
            max_video_preview="0",
            unavailable_after="2030-01-02T03:04:05",
            other="noarchive",
        )
        form = _form(data, max_length=None)
        assert form.is_valid(), form.errors
        assert form.cleaned_data["robots"] == (
            "noindex,follow,nosnippet,max-snippet:-1,max-image-preview:standard,max-video-preview:0,"
            "noimageindex,unavailable_after: 2030-01-02T03:04:05+00:00,noarchive"
        )

    def test_too_long(self):
        form = _form(_data(index="0", follow="0", nosnippet=True, max_snippet="50"), max_length=20)
        assert not form.is_valid()
        assert form.errors.as_data()["robots"][0].code == "max_length"
        assert "the limit is 20" in str(form.errors)

    def test_unknown_extra_refused(self):
        form = _form(_data(other="noarchive, frobnicate"))
        assert not form.is_valid()
        assert form.errors.as_data()["robots"][0].code == "unknown"
        assert "frobnicate" in str(form.errors)

    def test_malformed_extra_refused(self):
        form = _form(_data(other="max-snippet:abc"))
        assert not form.is_valid()

    def test_out_of_range_number_refused(self):
        form = _form(_data(max_snippet="-2"))
        assert not form.is_valid()
        assert "greater than or equal to -1" in str(form.errors)

    @pytest.mark.parametrize("token", sorted(INEFFECTIVE))
    def test_ineffective_accepted(self, token):
        form = _form(_data(other=token))
        assert form.is_valid(), form.errors
        assert form.cleaned_data["robots"] == token

    def test_help_text_names_noarchive(self):
        assert "noarchive" in str(RobotsDirectivesField().help_text)

    def test_decompress_round_trip(self):
        widget = RobotsDirectivesField().widget
        values = widget.decompress("noindex,nofollow,nosnippet,max-snippet:5,noarchive")
        assert values[:3] == ["0", "0", True]
        assert values[6] == 5
        assert values[-1] == "noarchive"
        assert widget.decompress("") == ["", "", False, False, False, False, None, "", None, None, ""]

    def test_widget_renders_labelled_controls(self):
        html = str(_form(None)["robots"])
        assert 'name="robots_0"' in html and 'name="robots_10"' in html
        assert '<label for="id_robots_0">' in html
        assert 'type="datetime-local"' in html


ADMIN_ADD_PAGES = [
    ("seo_suite.contrib.seopath", "/admin/seo_suite_seopath/seopath/add/"),
    ("seo_suite.contrib.seoobject", "/admin/seo_suite_seoobject/seoobject/add/"),
]


@pytest.fixture
def admin_client(django_user_model):
    user = django_user_model.objects.create_superuser("admin", "admin@example.com", "pw")
    client = Client()
    client.force_login(user)
    return client


@pytest.mark.django_db
class TestContribAdmins:
    @pytest.mark.parametrize(("app", "url"), ADMIN_ADD_PAGES)
    def test_admin_renders_the_widget(self, app, url, admin_client):
        if not apps.is_installed(app):
            pytest.skip(f"{app} is not installed in this variant")
        html = admin_client.get(url).content.decode()
        assert 'name="robots_0"' in html
        assert "seo-robots-directives" in html

    def test_seopath_admin_saves_the_compact_form(self, admin_client):
        if not apps.is_installed("seo_suite.contrib.seopath"):
            pytest.skip("seopath not installed")
        from seo_suite.contrib.seopath.models import SeoPath

        data = {
            "path": "/saved/",
            "site_id": "",
            "language": "",
            "extra_jsonld": "[]",
            **_data(index="0", follow="1", other="noarchive"),
        }
        response = admin_client.post("/admin/seo_suite_seopath/seopath/add/", data)
        assert response.status_code == 302, response.content.decode()[:2000]
        assert SeoPath.objects.get(path="/saved/").robots == "noindex,follow,noarchive"


# ---- system checks ---------------------------------------------------------------


class TestChecks:
    @pytest.mark.parametrize(
        "conf",
        [
            {"DEFAULTS": {"robots": "max-snippet:abc"}},
            {"DEFAULTS": {"robots": 42}},
            {"DEFAULTS": {"robots": {"index": "maybe"}}},
            {"SITE_DEFAULTS": {1: {"robots": "noindex, Ünï"}}},
        ],
    )
    def test_e031(self, conf):
        with override_settings(SEO_SUITE=conf):
            assert [m.id for m in seo_checks.check_robots_values()] == ["seo_suite.E031"]

    @pytest.mark.parametrize(
        "conf",
        [
            {"DEFAULTS": {"robots": "index, follow, noarchive"}},
            {"SITE_DEFAULTS": {None: {"robots": {"extras": ["made-up"]}}}},
        ],
    )
    def test_w033(self, conf):
        with override_settings(SEO_SUITE=conf):
            assert [m.id for m in seo_checks.check_robots_values()] == ["seo_suite.W033"]

    @pytest.mark.parametrize(
        "conf",
        [
            {},
            {"DEFAULTS": {"robots": None}},
            {"DEFAULTS": {"robots": ""}},
            {"DEFAULTS": {"robots": R(index=False, max_snippet=5)}},
            {"SITE_DEFAULTS": {1: {"robots": {"index": False}}, None: {"title": "x"}}},
            {"DEFAULTS": "not a dict", "SITE_DEFAULTS": ["nope"]},
        ],
    )
    def test_valid_values(self, conf):
        with override_settings(SEO_SUITE=conf):
            assert seo_checks.check_robots_values() == []


# ---- regression tests from the architecture review --------------------------------


class TestReviewRegressions:
    @pytest.mark.parametrize(
        "text",
        [
            "unavailable_after: 25 Jun 99999999999999999999 15:00:00 GMT",
            "unavailable_after: 25 Jun 2010 99999999:00:00",
        ],
    )
    def test_overflowing_dates_do_not_raise(self, text):
        assert R.parse(text).unavailable_after is None
        assert SeoMetadata.partial(robots=text).finalize().robots.startswith("unavailable_after:")

    def test_finalize_survives_any_error(self, monkeypatch, caplog, settings):
        from seo_suite import metadata

        def broken(text):
            raise RuntimeError("boom")

        monkeypatch.setattr(metadata, "_normalised_text", broken)
        settings.SEO_SUITE = {**settings.SEO_SUITE, "ROBOTS_NORMALISE": True}
        with caplog.at_level(logging.ERROR, logger="seo_suite"):
            assert SeoMetadata.partial(robots="noindex").finalize().robots is None
        assert "could not be read" in caplog.text

    @pytest.mark.parametrize("extra", ["foo, noindex", "foo\r\nSet-Cookie: a", "x\x00"])
    def test_extras_that_change_meaning_are_refused(self, extra):
        with pytest.raises(ValueError):
            R(extras=(extra,))

    def test_keyword_only(self):
        with pytest.raises(TypeError):
            R(False)  # noqa: FBT003

    @pytest.mark.parametrize("value", [0, 1, "yes"])
    def test_index_must_be_bool(self, value):
        with pytest.raises(TypeError):
            R(index=value)

    def test_header_safe_output(self):
        directives = R.parse("noindex, ünï, max-snippet:abc, noarchive, custom:" + "x" * 80)
        assert directives.serialise(header_safe=True) == "noindex, noarchive"
        assert "ünï" in directives.serialise()

    def test_date_only_value(self):
        assert R.parse("unavailable_after: 2027-03-04").unavailable_after == datetime(2027, 3, 4, tzinfo=UTC)

    def test_robots_directives_after_a_receiver_assigned_a_dict(self):
        finalized = SeoMetadata().finalize()
        finalized.robots = {"index": False}
        assert finalized.robots_directives.is_noindex
        finalized.robots = 42
        assert finalized.robots_directives == R(extras=("42",))

    def test_lazy_translation_is_read(self):
        from django.utils.translation import gettext_lazy

        assert SeoMetadata.partial(robots=gettext_lazy("noindex")).finalize().robots == "noindex"

    def test_dict_value_with_a_comma_cannot_add_directives(self):
        directives = R.from_value({"max_snippet": "5, noindex"})
        assert not directives.is_noindex
        assert directives.extras == ("max-snippet:5  noindex",)
        assert R.from_value({"unavailable_after": "Fri, 25 Jun 2010 15:00:00 GMT"}).unavailable_after == datetime(
            2010, 6, 25, 15, tzinfo=UTC
        )

    @override_settings(USE_TZ=False, TIME_ZONE="America/Chicago")
    def test_form_keeps_the_date_without_time_zone_support(self):
        form = _form(_data(unavailable_after="2030-01-02T03:04:05"))
        assert form.is_valid(), form.errors
        stored = form.cleaned_data["robots"]
        values = RobotsDirectivesField().widget.decompress(stored)
        assert values[9] == datetime(2030, 1, 2, 3, 4, 5)

    def test_required_field_refuses_all_inherit(self):
        from django import forms

        class RequiredForm(forms.Form):
            robots = RobotsDirectivesField(required=True)

        assert not RequiredForm(_data()).is_valid()
        assert RequiredForm(_data(index="0")).is_valid()


# ---- regression tests from the code review ------------------------------------------


class TestCodeReviewRegressions:
    def test_scoped_token_after_the_first_is_replaced(self):
        response = HttpResponse("x")
        response["X-Robots-Tag"] = "noarchive, otherbot: noindex"
        with override_settings(SEO_SUITE={"INDEXING_GUARD": True}):
            out = RobotsTagMiddleware(lambda request: response)(rf.get("/"))
        assert out["X-Robots-Tag"] == GUARD_ROBOTS

    def test_header_leaves_out_unsafe_extras(self):
        response = HttpResponse("x")
        response["X-Robots-Tag"] = "max-snippet:abc, noarchive"
        with override_settings(SEO_SUITE={"INDEXING_GUARD": True}):
            out = RobotsTagMiddleware(lambda request: response)(rf.get("/"))
        assert out["X-Robots-Tag"] == "noindex, nofollow, noarchive"

    def test_ror_keeps_the_left_operand_first(self):
        assert ("noarchive" | R(extras=("x",))).extras == ("noarchive", "x")
        assert (R(extras=("x",)) | "noarchive").extras == ("x", "noarchive")

    def test_tab_inside_a_token(self):
        assert R.parse("max-snippet:\t50") == R(max_snippet=50)

    def test_negated_name_set_to_false(self):
        assert R.from_value({"noindex": False, "nofollow": False}) == R(index=True, follow=True)

    def test_lazy_values(self):
        from django.utils.translation import gettext_lazy

        assert is_noindex(gettext_lazy("noindex"))
        with override_settings(SEO_SUITE={"DEFAULTS": {"robots": gettext_lazy("noindex")}}):
            assert seo_checks.check_robots_values() == []

    def test_dates_are_stored_in_utc(self):
        chicago = timezone(timedelta(hours=-6))
        directives = R(unavailable_after=datetime(2029, 12, 31, 18, tzinfo=chicago))
        assert str(directives) == "unavailable_after: 2030-01-01T00:00:00+00:00"
        assert str(R.parse("unavailable_after: 2029-12-31T18:00:00-06:00")) == str(directives)

    def test_own_control_directives_refused_in_other(self):
        form = _form(_data(index="1", other="noindex"))
        assert not form.is_valid()
        assert form.errors.as_data()["robots"][0].code == "own_control"

    def test_value_on_an_ineffective_directive_refused(self):
        form = _form(_data(other="noarchive:x"))
        assert not form.is_valid()
        assert form.errors.as_data()["robots"][0].code == "no_value"

    @override_settings(TIME_ZONE="America/Chicago")
    def test_date_control_is_utc_and_ambiguous_local_hours_save(self):
        # 06:30 UTC on 2025-11-02 is 01:30 in Chicago, an hour that happens twice there.
        stored = "unavailable_after: 2025-11-02T06:30:00+00:00"
        widget = RobotsDirectivesField().widget
        values = widget.decompress(stored)
        assert values[9] == datetime(2025, 11, 2, 6, 30)
        form = _form(_data(unavailable_after="2025-11-02T06:30:00"))
        assert form.is_valid(), form.errors
        assert form.cleaned_data["robots"] == "unavailable_after: 2025-11-02T06:30:00+00:00"

    def test_microseconds_dropped(self):
        values = RobotsDirectivesField().widget.decompress("unavailable_after: 2030-01-01T00:00:00.123456+00:00")
        assert values[9] == datetime(2030, 1, 1)

    def test_widget_group_has_an_accessible_name(self):
        from django import forms

        class LabelledForm(forms.Form):
            robots = RobotsDirectivesField(label="Robots")

        html = str(LabelledForm()["robots"])
        assert 'role="group" aria-label="Robots"' in html

    @pytest.mark.django_db
    def test_for_db_field(self):
        if not apps.is_installed("seo_suite.contrib.seopath"):
            pytest.skip("seopath not installed")
        from django import forms

        from seo_suite.contrib.seopath.models import SeoPath

        db_field = SeoPath._meta.get_field("robots")
        field = RobotsDirectivesField.for_db_field(db_field, widget=forms.TextInput)
        assert field.max_length == 100
        assert field.required is False
        assert str(field.label) == "Robots"
        assert isinstance(field.widget, type(RobotsDirectivesField().widget))

    @pytest.mark.django_db
    def test_admin_resaves_an_existing_row_unchanged(self, admin_client):
        if not apps.is_installed("seo_suite.contrib.seopath"):
            pytest.skip("seopath not installed")
        from seo_suite.contrib.seopath.models import SeoPath

        row = SeoPath.objects.create(path="/resave/", robots="NOINDEX,follow,noarchive")
        url = f"/admin/seo_suite_seopath/seopath/{row.pk}/change/"
        page = admin_client.get(url).content.decode()
        assert 'value="0" selected' in page  # noindex shown in the Indexing control
        widget = RobotsDirectivesField().widget
        data = {"path": "/resave/", "site_id": "", "language": "", "extra_jsonld": "[]", "title": "New title"}
        for i, value in enumerate(widget.decompress(row.robots)):
            if value not in (None, "", False):
                data[f"robots_{i}"] = "on" if value is True else str(value)
        response = admin_client.post(url, data)
        assert response.status_code == 302, response.content.decode()[:2000]
        row.refresh_from_db()
        assert (row.title, row.robots) == ("New title", "noindex,follow,noarchive")
