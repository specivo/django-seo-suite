"""The extension-point stability contract that extensions depend on.

Mechanism tests run everywhere. The install-and-go test runs only when the fake
extension app is installed (SEO_SUITE_TEST_PRO=1).
"""

import pytest
from django.apps import apps as _apps
from django.test import RequestFactory, override_settings

from seo_suite.context import resolve_seo
from seo_suite.providers import Context, Provider
from seo_suite.providers.registry import provider_registry, renderer_registry
from seo_suite.resolver import Resolver

rf = RequestFactory()
PRO_INSTALLED = _apps.is_installed("tests.fakepro")


# --------------------------------------------------------------------- mechanisms
class TestRegistryAppend:
    def test_register_and_unregister(self):
        class P(Provider):
            priority = 35

            def provide(self, context):
                return None

        p = P()
        provider_registry.register(p, name="probe")
        assert "probe" in provider_registry
        provider_registry.unregister("probe")
        assert "probe" not in provider_registry

    def test_registration_idempotent_by_name(self):
        class P(Provider):
            def provide(self, context):
                return None

        before = len(provider_registry)
        provider_registry.register(P(), name="dupe")
        provider_registry.register(P(), name="dupe")
        assert len(provider_registry) == before + 1
        provider_registry.unregister("dupe")

    def test_priority_ordering(self):
        order = []

        def make(pr):
            class P(Provider):
                priority = pr

                def provide(self, context):
                    order.append(pr)
                    return None

            return P()

        provider_registry.clear()
        provider_registry.register(make(50), name="hi")
        provider_registry.register(make(10), name="lo")
        provider_registry.register(make(35), name="mid")
        Resolver().resolve(Context(path="/"))
        assert order == [10, 35, 50]


class TestRendererInjection:
    def test_renderer_fragment_in_head(self):
        renderer_registry.register("probe_r", lambda request, seo: '<meta name="x" content="1">')
        from django.template import Context as TplContext
        from django.template import Template

        out = Template("{% load seo_suite %}{% seo_extra_head %}").render(
            TplContext({"request": rf.get("/")})
        )
        assert '<meta name="x" content="1">' in out


class TestSeoHeadRenderingSignal:
    def test_signal_fragment_collected(self):
        from seo_suite.signals import seo_head_rendering

        def receiver(sender, request, metadata, **kwargs):
            return '<meta name="sig" content="1">'

        seo_head_rendering.connect(receiver, dispatch_uid="probe_sig")
        try:
            from django.template import Context as TplContext
            from django.template import Template

            out = Template("{% load seo_suite %}{% seo_extra_head %}").render(
                TplContext({"request": rf.get("/")})
            )
            assert '<meta name="sig" content="1">' in out
        finally:
            seo_head_rendering.disconnect(dispatch_uid="probe_sig")


class TestAutodiscoverConvention:
    def test_seo_extensions_module_imported_at_startup(self):
        from tests.testapp import seo_extensions

        assert seo_extensions.DISCOVERED["count"] >= 1


class TestEntryPointLoading:
    def test_entry_point_callable_invoked(self, monkeypatch):
        called = {}

        class FakeEP:
            name = "fake"

            def load(self):
                def register():
                    called["ran"] = True

                return register

        import importlib.metadata as md

        monkeypatch.setattr(md, "entry_points", lambda group=None: [FakeEP()])
        from seo_suite.extension import _load_entry_points

        _load_entry_points()
        assert called.get("ran") is True

    def test_broken_entry_point_does_not_raise(self, monkeypatch):
        class BadEP:
            name = "bad"

            def load(self):
                raise RuntimeError("boom")

        import importlib.metadata as md

        monkeypatch.setattr(md, "entry_points", lambda group=None: [BadEP()])
        from seo_suite.extension import _load_entry_points

        _load_entry_points()  # must swallow the error


class TestSwappableResolverContract:
    def test_resolver_class_setting_respected(self):
        with override_settings(SEO_SUITE={"RESOLVER_CLASS": "tests.test_extension_points.TaggingResolver"}):
            from seo_suite.resolver import get_resolver, reset_resolver

            reset_resolver()
            assert isinstance(get_resolver(), TaggingResolver)
            reset_resolver()


class TaggingResolver(Resolver):
    pass


# --------------------------------------------------------------- install-and-go
@pytest.mark.skipif(not PRO_INSTALLED, reason="fakepro not installed (set SEO_SUITE_TEST_PRO=1)")
class TestInstallAndGo:
    def test_provider_registered_at_intermediate_priority(self):
        names = {type(p).__name__: p.priority for p in provider_registry.get_all()}
        assert "ProKeywordsProvider" in names
        assert names["ProKeywordsProvider"] == 35

    def test_pro_provider_participates_below_object(self):
        class _Obj:
            def get_seo_metadata(self, context):
                from seo_suite.metadata import SeoMetadata

                return SeoMetadata.partial(title="ObjTitle")

        result = resolve_seo(rf.get("/"), obj=_Obj())
        assert result.title == "ObjTitle"
        assert result.meta_keywords == "pro-keywords"  # pro provider contributed

    def test_pro_schema_profile_registered(self):
        from seo_suite.schema.registry import schema_registry

        assert "pro:Demo" in schema_registry

    def test_pro_profile_validation_attributes_are_honoured(self):
        from seo_suite.providers import Context
        from seo_suite.schema import build_profiles, validate_jsonld

        (block,) = build_profiles(["pro:Recipe"], None, Context(path="/"))
        assert validate_jsonld(block) == []
        broken = {"@context": "https://schema.org", "@type": "Recipe", "name": "x", "image": "/soup.png",
                  "datePublished": "May 7"}  # fmt: skip
        found = {(f.rule_id, f.path) for f in validate_jsonld(broken)}
        assert found == {("jsonld.required", "$.recipeIngredient"), ("jsonld.url", "$.image"),
                         ("jsonld.date", "$.datePublished")}  # fmt: skip

    def test_pro_renderer_and_signal(self):
        from django.template import Context as TplContext
        from django.template import Template

        from tests.fakepro import seo_extensions

        out = Template("{% load seo_suite %}{% seo_head %}").render(
            TplContext({"request": rf.get("/")})
        )
        assert 'name="pro-verify"' in out
        assert seo_extensions.EVENTS["resolved"] >= 1


# ------------------------------------------------- resolved metadata is mutable
def _render_head(request, seo=None):
    from django.template import Context as TplContext
    from django.template import Template

    ctx = {"request": request}
    if seo is not None:
        ctx["seo"] = seo
    return Template("{% load seo_suite %}{% seo_head %}").render(TplContext(ctx))


@pytest.mark.django_db
class TestResolvedMetadataMutation:
    def _receiver(self, sender, metadata, **kwargs):
        metadata.title = "Changed by receiver"
        metadata.robots = "noindex,nofollow"

    def test_receiver_can_set_scalar_fields(self):
        from seo_suite.context import attach_seo
        from seo_suite.signals import seo_metadata_resolved
        from tests.testapp.models import Page

        page = Page.objects.create(title="Original", slug="mut")
        seo_metadata_resolved.connect(self._receiver, dispatch_uid="probe_mutate")
        try:
            request = rf.get("/")
            attach_seo(request, obj=page)
            out = _render_head(request)
        finally:
            seo_metadata_resolved.disconnect(dispatch_uid="probe_mutate")
        assert "<title>Changed by receiver | Example</title>" in out
        assert '<meta name="robots" content="noindex,nofollow">' in out

    def test_mutation_does_not_leak_into_cache(self):
        from seo_suite.signals import seo_metadata_resolved
        from tests.testapp.models import Page

        page = Page.objects.create(title="Original", slug="mut-cache")
        with override_settings(SEO_SUITE={"CACHE_TTL": 300, "DEFAULTS": {"title_suffix": " | Example"}}):
            seo_metadata_resolved.connect(self._receiver, dispatch_uid="probe_mutate")
            try:
                first = resolve_seo(rf.get("/"), obj=page)
            finally:
                seo_metadata_resolved.disconnect(dispatch_uid="probe_mutate")
            assert first.title == "Changed by receiver"

            second = resolve_seo(rf.get("/"), obj=page)  # cache hit, no receiver
            out = _render_head(rf.get("/"), second)
        assert second.title == "Original"
        assert "<title>Original | Example</title>" in out


# ------------------------------------------- receivers/renderers are isolated
def _seo_errors(caplog):
    return [r for r in caplog.records if r.name == "seo_suite" and r.levelname == "ERROR"]


class TestRobustDispatch:
    @pytest.fixture(autouse=True)
    def _no_db_providers(self):
        # Contrib providers would hit the DB (and log their own error) without django_db.
        provider_registry.clear()

    def test_raising_resolved_receiver_does_not_break_page(self, caplog):
        from seo_suite.signals import seo_metadata_resolved

        def boom(sender, **kwargs):
            raise RuntimeError("receiver boom")

        seo_metadata_resolved.connect(boom, dispatch_uid="probe_boom_resolved")
        try:
            with caplog.at_level("ERROR", logger="seo_suite"):
                out = _render_head(rf.get("/"))
        finally:
            seo_metadata_resolved.disconnect(dispatch_uid="probe_boom_resolved")
        assert "<title>" in out or '<meta name="robots"' in out
        errors = _seo_errors(caplog)
        assert len(errors) == 1
        assert errors[0].exc_info and isinstance(errors[0].exc_info[1], RuntimeError)

    def test_raising_head_rendering_receiver_does_not_break_page(self, caplog):
        from seo_suite.signals import seo_head_rendering

        def boom(sender, **kwargs):
            raise RuntimeError("head boom")

        def good(sender, **kwargs):
            return '<meta name="still-here" content="1">'

        seo_head_rendering.connect(boom, dispatch_uid="probe_boom_head")
        seo_head_rendering.connect(good, dispatch_uid="probe_good_head")
        try:
            with caplog.at_level("ERROR", logger="seo_suite"):
                out = _render_head(rf.get("/"))
        finally:
            seo_head_rendering.disconnect(dispatch_uid="probe_boom_head")
            seo_head_rendering.disconnect(dispatch_uid="probe_good_head")
        assert '<meta name="still-here" content="1">' in out
        assert "RuntimeError" not in out
        assert len(_seo_errors(caplog)) == 1

    def test_raising_renderer_is_logged(self, caplog):
        def bad_renderer(request, seo):
            raise RuntimeError("renderer boom")

        renderer_registry.register("probe_bad_renderer", bad_renderer)
        renderer_registry.register("probe_good_renderer", lambda request, seo: '<meta name="ok" content="1">')
        with caplog.at_level("ERROR", logger="seo_suite"):
            out = _render_head(rf.get("/"))
        assert '<meta name="ok" content="1">' in out
        assert len(_seo_errors(caplog)) == 1


# ------------------------------------------------------------- import surface
# The abstract contrib bases live outside the contrib apps' models modules, so they
# resolve even when those apps are not installed; only contenttypes is required.
_NEEDS_APP = {"AbstractSeoObject": "django.contrib.contenttypes"}


class TestImportSurface:
    def test_every_public_name_resolves(self):
        import seo_suite.extension as ext

        expected = {
            "FinalizedSeoMetadata",
            "BaseResolver",
            "Resolver",
            "get_resolver",
            "SchemaProfile",
            "schema_registry",
            "build_profiles",
            "SeoColumnsMixin",
            "AbstractSeoColumns",
            "AbstractSeoPath",
            "AbstractSeoObject",
            "autodiscover_extensions",
            "indexing_blocked",
            "apply_indexing_guard",
        }
        assert expected <= set(ext.__all__)
        for name in ext.__all__:
            app = _NEEDS_APP.get(name)
            if app and not _apps.is_installed(app):
                continue
            assert getattr(ext, name) is not None, name

    def test_lazy_names_listed_by_dir(self):
        import seo_suite.extension as ext

        assert {"SeoColumnsMixin", "AbstractSeoColumns", "AbstractSeoPath", "AbstractSeoObject"} <= set(dir(ext))

    def test_reexports_are_the_canonical_objects(self):
        import seo_suite.extension as ext
        from seo_suite.contrib.base import AbstractSeoColumns
        from seo_suite.metadata import FinalizedSeoMetadata
        from seo_suite.providers.model_mixin import SeoColumnsMixin
        from seo_suite.schema.registry import schema_registry

        assert ext.FinalizedSeoMetadata is FinalizedSeoMetadata
        assert ext.Resolver is Resolver
        assert ext.schema_registry is schema_registry
        assert ext.SeoColumnsMixin is SeoColumnsMixin
        assert ext.AbstractSeoColumns is AbstractSeoColumns

    def test_unknown_name_raises_attribute_error(self):
        import seo_suite.extension as ext

        with pytest.raises(AttributeError):
            ext.DoesNotExist  # noqa: B018

    @pytest.mark.skipif(not _apps.is_installed("seo_suite.contrib.seopath"), reason="seopath not installed")
    def test_legacy_seopath_import_path(self):
        import seo_suite.extension as ext
        from seo_suite.contrib.seopath.models import AbstractSeoPath

        assert AbstractSeoPath is ext.AbstractSeoPath

    @pytest.mark.skipif(not _apps.is_installed("seo_suite.contrib.seoobject"), reason="seoobject not installed")
    def test_legacy_seoobject_import_path(self):
        import seo_suite.extension as ext
        from seo_suite.contrib.seoobject.models import AbstractSeoObject

        assert AbstractSeoObject is ext.AbstractSeoObject


class TestEntryPointTargets:
    def test_class_target_is_not_instantiated(self, monkeypatch, caplog):
        created = []

        class Target:
            def __init__(self):
                created.append(self)

        class ClassEP:
            name = "class-target"

            def load(self):
                return Target

        import importlib.metadata as md

        monkeypatch.setattr(md, "entry_points", lambda group=None: [ClassEP()])
        from seo_suite.extension import _load_entry_points

        with caplog.at_level("WARNING", logger="seo_suite"):
            _load_entry_points()
        assert created == []
        assert any(r.levelname == "WARNING" and "class-target" in r.getMessage() for r in caplog.records)
