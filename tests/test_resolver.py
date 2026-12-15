"""Resolver precedence, provider discovery, swappable class, defensive behavior."""

import pytest
from django.test import override_settings

from seo_suite.metadata import SeoMetadata
from seo_suite.providers import (
    PRECEDENCE_GLOBAL,
    PRECEDENCE_OBJECT,
    PRECEDENCE_PATH,
    PRECEDENCE_SITE,
    PRECEDENCE_VIEW,
    Context,
    Provider,
)
from seo_suite.providers.registry import provider_registry
from seo_suite.resolver import BaseResolver, Resolver, get_resolver, reset_resolver


class _StubProvider(Provider):
    def __init__(self, metadata, priority):
        self.priority = priority
        self._metadata = metadata

    def provide(self, context):
        return self._metadata


class _DummyObject:
    def __init__(self, metadata):
        self._md = metadata

    def get_seo_metadata(self, context):
        return self._md


@pytest.fixture(autouse=True)
def _empty_registry():
    """These tests exercise resolver mechanics in isolation from contrib providers."""
    provider_registry.clear()
    yield


@pytest.fixture
def resolver():
    return Resolver()


class TestDefaults:
    def test_global_defaults_applied(self, resolver):
        # settings_test sets DEFAULTS title_suffix " | Example", robots index,follow
        result = resolver.resolve(Context(path="/"))
        assert result.title_suffix == " | Example"
        assert result.robots == "index, follow"

    def test_site_defaults_override_global(self, resolver):
        with override_settings(
            SEO_SUITE={
                "DEFAULTS": {"robots": "index,follow"},
                "SITE_DEFAULTS": {None: {"robots": "noindex"}},
            }
        ):
            result = resolver.resolve(Context(path="/"))
        assert result.robots == "noindex"


class TestPrecedence:
    def test_view_beats_object_beats_path(self, resolver):
        provider_registry.register(
            _StubProvider(SeoMetadata.partial(title="path"), PRECEDENCE_PATH)
        )
        obj = _DummyObject(SeoMetadata.partial(title="object"))
        view = _DummyObject(SeoMetadata.partial(title="view"))
        result = resolver.resolve(Context(path="/", object=obj, view=view))
        assert result.title == "view"

    def test_object_beats_path(self, resolver):
        provider_registry.register(
            _StubProvider(SeoMetadata.partial(title="path", meta_description="pd"), PRECEDENCE_PATH)
        )
        obj = _DummyObject(SeoMetadata.partial(title="object"))
        result = resolver.resolve(Context(path="/", object=obj))
        assert result.title == "object"
        assert result.meta_description == "pd"  # path's field survives

    def test_intermediate_priority_provider(self, resolver):
        # An extension provider at priority 35 sits between PATH(30) and OBJECT(40).
        provider_registry.register(
            _StubProvider(SeoMetadata.partial(title="path"), PRECEDENCE_PATH)
        )
        provider_registry.register(
            _StubProvider(SeoMetadata.partial(title="ext35"), 35)
        )
        result = resolver.resolve(Context(path="/"))
        assert result.title == "ext35"

        obj = _DummyObject(SeoMetadata.partial(title="object"))
        result2 = resolver.resolve(Context(path="/", object=obj))
        assert result2.title == "object"  # object (40) still wins over ext (35)


class TestSocialMergeThroughResolver:
    """Image precedence and explicit empties end to end (resolver + template)."""

    @staticmethod
    def _render(result):
        from django.template import Context as TplContext
        from django.template import Template

        return Template("{% load seo_suite %}{% seo_head %}").render(TplContext({"seo": result}))

    def test_object_image_beats_default_og_image(self, resolver):
        with override_settings(SEO_SUITE={"DEFAULTS": {"og": {"image": "/default.png"}}}):
            obj = _DummyObject(SeoMetadata.partial(og_image="/obj.png"))
            result = resolver.resolve(Context(path="/", object=obj))
        out = self._render(result)
        assert '<meta property="og:image" content="/obj.png">' in out
        assert '<meta name="twitter:image" content="/obj.png">' in out
        assert "/default.png" not in out

    def test_view_empty_og_image_clears_object_image(self, resolver):
        from django.views.generic import TemplateView

        from seo_suite.providers.view_mixin import SeoViewMixin

        class _View(SeoViewMixin, TemplateView):
            seo_og_image = ""

        obj = _DummyObject(SeoMetadata.partial(og_image="/obj.png", title="T"))
        with override_settings(SEO_SUITE={"DEFAULTS": {"og": {"image": "/default.png"}}}):
            result = resolver.resolve(Context(path="/", object=obj, view=_View()))
        out = self._render(result)
        assert "og:image" not in out
        assert "twitter:image" not in out
        assert '<meta name="twitter:card" content="summary">' in out

    def test_view_jsonld_none_drops_object_profiles(self, resolver):
        obj = _DummyObject(SeoMetadata.partial(jsonld=[{"@type": "Article"}]))
        view = _DummyObject(SeoMetadata.partial(jsonld=None))
        result = resolver.resolve(Context(path="/", object=obj, view=view))
        assert result.jsonld == []

    def test_view_jsonld_list_still_accumulates(self, resolver):
        obj = _DummyObject(SeoMetadata.partial(jsonld=[{"@type": "Article"}]))
        view = _DummyObject(SeoMetadata.partial(jsonld=[{"@type": "BreadcrumbList"}]))
        result = resolver.resolve(Context(path="/", object=obj, view=view))
        assert result.jsonld == [{"@type": "Article"}, {"@type": "BreadcrumbList"}]

    def test_layer_above_og_clear_sets_keys_again(self, resolver):
        provider_registry.register(
            _StubProvider(SeoMetadata.partial(og={"type": "article", "site_name": "Acme"}), PRECEDENCE_PATH)
        )
        obj = _DummyObject(SeoMetadata.partial(og=None))
        view = _DummyObject(SeoMetadata.partial(og={"type": "website"}))
        result = resolver.resolve(Context(path="/", object=obj, view=view))
        assert result.og.get("type") == "website"
        assert "site_name" not in result.og


class TestProviderDiscovery:
    def test_no_registry_providers_means_no_db_layer(self, resolver):
        assert len(provider_registry) == 0
        result = resolver.resolve(Context(path="/"))
        # Only defaults contribute.
        assert result.title is None

    def test_abstaining_provider_ignored(self, resolver):
        provider_registry.register(_StubProvider(None, PRECEDENCE_PATH))
        result = resolver.resolve(Context(path="/"))
        assert result.title is None


class TestDefensiveBehavior:
    def test_failing_provider_does_not_break_resolution(self, resolver):
        class _Boom(Provider):
            priority = PRECEDENCE_PATH

            def provide(self, context):
                raise RuntimeError("boom")

        provider_registry.register(_Boom())
        obj = _DummyObject(SeoMetadata.partial(title="object"))
        result = resolver.resolve(Context(path="/", object=obj))
        assert result.title == "object"

    def test_failing_object_does_not_break_resolution(self, resolver):
        class _BadObj:
            def get_seo_metadata(self, context):
                raise ValueError("nope")

        result = resolver.resolve(Context(path="/", object=_BadObj()))
        assert result.robots == "index, follow"  # defaults still applied


class TestSwappableResolver:
    def test_get_resolver_uses_setting(self):
        with override_settings(SEO_SUITE={"RESOLVER_CLASS": "tests.test_resolver.CustomResolver"}):
            reset_resolver()
            r = get_resolver()
            assert isinstance(r, CustomResolver)
        reset_resolver()

    def test_default_resolver_is_resolver(self):
        reset_resolver()
        assert isinstance(get_resolver(), Resolver)


class CustomResolver(Resolver):
    """Used by TestSwappableResolver via import string."""

    def collect_layers(self, context):
        layers = super().collect_layers(context)
        layers.append((PRECEDENCE_OBJECT, SeoMetadata.partial(title="custom-injected")))
        return layers


class TestCustomResolverBehavior:
    def test_custom_resolver_injects_layer(self):
        r = CustomResolver()
        result = r.resolve(Context(path="/"))
        assert result.title == "custom-injected"


class TestBaseResolverContract:
    def test_base_collect_layers_not_implemented(self):
        with pytest.raises(NotImplementedError):
            BaseResolver().resolve(Context(path="/"))


class _LayerView:
    def __init__(self, metadata):
        self._md = metadata

    def get_seo_metadata(self, context):
        return self._md


LAYER_SETTINGS = {
    "DEFAULTS": {"title": "global"},
    "SITE_DEFAULTS": {None: {"title": "site"}, 7: {"title": "site-7"}},
}


def _all_layers_context(site_id=None):
    provider_registry.register(_StubProvider(SeoMetadata.partial(title="early"), 5), name="p5")
    provider_registry.register(_StubProvider(SeoMetadata.partial(title="path"), PRECEDENCE_PATH), name="p30")
    provider_registry.register(_StubProvider(SeoMetadata.partial(title="ext"), 35), name="p35")
    provider_registry.register(_StubProvider(SeoMetadata.partial(title="prov50"), PRECEDENCE_VIEW), name="p50")
    obj = _DummyObject(SeoMetadata.partial(title="object"))
    view = _LayerView(SeoMetadata.partial(title="view"))
    return Context(path="/", object=obj, view=view, site_id=site_id)


class TestLayerOrderPinned:
    """Pins the exact (priority, layer) order of ``collect_layers`` for all five layer kinds."""

    def test_full_layer_order(self):
        context = _all_layers_context()
        with override_settings(SEO_SUITE=LAYER_SETTINGS):
            layers = Resolver().collect_layers(context)
        assert [(prio, md.title) for prio, md in layers] == [
            (5, "early"),
            (PRECEDENCE_GLOBAL, "global"),
            (PRECEDENCE_SITE, "site"),
            (PRECEDENCE_PATH, "path"),
            (35, "ext"),
            (PRECEDENCE_OBJECT, "object"),
            # Equal priority: the registry provider was collected before the view (stable sort).
            (PRECEDENCE_VIEW, "prov50"),
            (PRECEDENCE_VIEW, "view"),
        ]

    def test_site_specific_layer_preferred(self):
        context = _all_layers_context(site_id=7)
        with override_settings(SEO_SUITE=LAYER_SETTINGS):
            layers = Resolver().collect_layers(context)
        assert (PRECEDENCE_SITE, "site-7") in [(prio, md.title) for prio, md in layers]


class _SiteOnlyResolver(Resolver):
    def get_site_layer(self, context):
        return SeoMetadata.partial(title="custom-site", meta_description="custom-site-desc")


class TestLayerHooks:
    def test_overriding_only_site_layer_changes_only_site_layer(self):
        context = _all_layers_context()
        with override_settings(SEO_SUITE=LAYER_SETTINGS):
            base = Resolver().collect_layers(context)
            custom = _SiteOnlyResolver().collect_layers(context)
        assert len(base) == len(custom)
        for (bp, bmd), (cp, cmd) in zip(base, custom, strict=True):
            assert bp == cp
            if bp == PRECEDENCE_SITE:
                assert cmd.title == "custom-site"
                assert cmd.meta_description == "custom-site-desc"
            else:
                assert cmd == bmd

    def test_each_hook_returns_its_layer(self):
        context = _all_layers_context()
        r = Resolver()
        with override_settings(SEO_SUITE=LAYER_SETTINGS):
            assert r.get_global_layer(context).title == "global"
            assert r.get_site_layer(context).title == "site"
            assert [(p, md.title) for p, md in r.get_provider_layers(context)] == [
                (5, "early"),
                (PRECEDENCE_PATH, "path"),
                (35, "ext"),
                (PRECEDENCE_VIEW, "prov50"),
            ]
            assert r.get_object_layer(context).title == "object"
            assert r.get_view_layer(context).title == "view"

    def test_hook_returning_none_drops_layer(self):
        class _NoGlobal(Resolver):
            def get_global_layer(self, context):
                return None

        with override_settings(SEO_SUITE=LAYER_SETTINGS):
            layers = _NoGlobal().collect_layers(Context(path="/"))
        assert [prio for prio, _md in layers] == [PRECEDENCE_SITE]

    def test_no_object_or_view_means_no_layer(self):
        r = Resolver()
        assert r.get_object_layer(Context(path="/")) is None
        assert r.get_view_layer(Context(path="/")) is None


class TestGetResolverExactType:
    def test_switching_back_to_base_class_takes_effect(self):
        reset_resolver()
        with override_settings(SEO_SUITE={"RESOLVER_CLASS": "tests.test_resolver.CustomResolver"}):
            assert type(get_resolver()) is CustomResolver
        assert type(get_resolver()) is Resolver
        reset_resolver()
