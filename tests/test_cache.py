"""Resolved-payload caching, generation-counter invalidation, signal-on-hit."""

import pytest
from django.contrib.auth.models import Group
from django.core.cache import cache as default_cache
from django.db import transaction
from django.test import RequestFactory, override_settings

from seo_suite import cache as cache_module
from seo_suite.metadata import SeoMetadata
from seo_suite.providers import PRECEDENCE_PATH, Context, Provider
from seo_suite.providers.registry import provider_registry
from seo_suite.resolver import Resolver
from seo_suite.signals import seo_cache_invalidate, seo_metadata_resolved
from tests.testapp.models import Page

rf = RequestFactory()
CACHE_ON = {"CACHE_TTL": 300, "DEFAULTS": {"robots": "index,follow"}}


class TestKeyConstruction:
    def test_no_object_means_no_key(self):
        assert cache_module.make_key(Context(path="/")) is None

    @pytest.mark.django_db
    def test_object_key_includes_identity(self):
        page = Page.objects.create(title="T", slug="t")
        with override_settings(SEO_SUITE=CACHE_ON):
            key = cache_module.make_key(Context(object=page, site_id=None, language="en"))
        assert "testapp.page" in key
        assert str(page.pk) in key


@pytest.mark.django_db
class TestCachingBehavior:
    def test_cache_hit_returns_stale_until_invalidated(self, django_capture_on_commit_callbacks):
        page = Page.objects.create(title="Original", slug="p")
        with override_settings(SEO_SUITE=CACHE_ON):
            r = Resolver()
            first = r.resolve(Context(object=page, language="en"))
            assert first.title == "Original"

            # mutate in memory only (no save) -> key unchanged -> cache hit
            page.title = "Changed"
            second = r.resolve(Context(object=page, language="en"))
            assert second.title == "Original"  # served from cache

            # explicit invalidation bumps generation (on commit) -> recompute
            with django_capture_on_commit_callbacks(execute=True):
                cache_module.invalidate_instance(page)
            third = r.resolve(Context(object=page, language="en"))
            assert third.title == "Changed"

    def test_disabled_cache_always_recomputes(self):
        page = Page.objects.create(title="A", slug="q")
        r = Resolver()  # default CACHE_TTL=0
        r.resolve(Context(object=page, language="en"))
        page.title = "B"
        assert r.resolve(Context(object=page, language="en")).title == "B"

    def test_post_save_invalidates(self, django_capture_on_commit_callbacks):
        page = Page.objects.create(title="First", slug="s")
        with override_settings(SEO_SUITE=CACHE_ON):
            r = Resolver()
            assert r.resolve(Context(object=page, language="en")).title == "First"
            page.title = "Second"
            with django_capture_on_commit_callbacks(execute=True):
                page.save()  # post_save -> invalidation on commit
            assert r.resolve(Context(object=page, language="en")).title == "Second"


@pytest.mark.django_db
class TestSignalFiresOnHitAndMiss:
    def test_resolved_signal_fires_each_resolve(self):
        page = Page.objects.create(title="X", slug="sig")
        calls = []

        def receiver(sender, metadata, context, **kwargs):
            calls.append(metadata.title)

        seo_metadata_resolved.connect(receiver, dispatch_uid="test_recv")
        try:
            with override_settings(SEO_SUITE=CACHE_ON):
                r = Resolver()
                r.resolve(Context(object=page, language="en"))  # miss
                r.resolve(Context(object=page, language="en"))  # hit
            assert len(calls) == 2  # fired on both
        finally:
            seo_metadata_resolved.disconnect(dispatch_uid="test_recv")

    def test_receiver_mutation_does_not_corrupt_cache(self):
        page = Page.objects.create(title="Base", slug="mut")
        state = {"mutate": True}

        def receiver(sender, metadata, context, **kwargs):
            if state["mutate"]:
                object.__setattr__(metadata, "title", "Mutated")

        seo_metadata_resolved.connect(receiver, dispatch_uid="test_mut")
        try:
            with override_settings(SEO_SUITE=CACHE_ON):
                r = Resolver()
                first = r.resolve(Context(object=page, language="en"))
                assert first.title == "Mutated"
                # Stop mutating; cache hit must return the un-mutated cached copy.
                state["mutate"] = False
                second = r.resolve(Context(object=page, language="en"))
                assert second.title == "Base"
        finally:
            seo_metadata_resolved.disconnect(dispatch_uid="test_mut")


@pytest.mark.django_db
class TestInvalidateSignal:
    def test_invalidate_signal_with_instance(self, django_capture_on_commit_callbacks):
        page = Page.objects.create(title="One", slug="inv")
        with override_settings(SEO_SUITE=CACHE_ON):
            r = Resolver()
            r.resolve(Context(object=page, language="en"))
            page.title = "Two"
            with django_capture_on_commit_callbacks(execute=True):
                seo_cache_invalidate.send(sender=None, instance=page)
            assert r.resolve(Context(object=page, language="en")).title == "Two"


# --- 0.4.0: reliable invalidation -----------------------------------------------


class _GroupNameProvider(Provider):
    """Probe provider: a third-party object's name becomes the title."""

    priority = PRECEDENCE_PATH

    def provide(self, context):
        if isinstance(context.object, Group):
            return SeoMetadata.partial(title=context.object.name)
        return None


class _UncacheableProvider(Provider):
    priority = PRECEDENCE_PATH
    cacheable = False

    def provide(self, context):
        return None


@pytest.mark.django_db
class TestCountersSurviveExpiry:
    def test_object_counter_recreated_after_expiry_does_not_reuse_old_entries(
        self, django_capture_on_commit_callbacks
    ):
        with django_capture_on_commit_callbacks(execute=True):
            page = Page.objects.create(title="Before", slug="exp")
        with override_settings(SEO_SUITE=CACHE_ON):
            r = Resolver()
            assert r.resolve(Context(object=page, language="en")).title == "Before"
            # Simulate the generation key expiring / being evicted.
            default_cache.delete(cache_module._generation_key("testapp.page", page.pk))
            page.title = "After"
            with django_capture_on_commit_callbacks(execute=True):
                page.save()
            assert r.resolve(Context(object=page, language="en")).title == "After"

    def test_counters_are_stored_without_expiry(self, django_capture_on_commit_callbacks):
        page = Page.objects.create(title="T", slug="noexp")
        with override_settings(SEO_SUITE=CACHE_ON):
            with django_capture_on_commit_callbacks(execute=True):
                cache_module.invalidate_instance(page)
            key = default_cache.make_key(cache_module._generation_key("testapp.page", page.pk))
            # LocMemCache records the expiry per key; None means "never expires".
            assert default_cache._expire_info[key] is None


@pytest.mark.django_db(transaction=True)
class TestInvalidationAfterCommit:
    def test_counter_bumps_only_when_the_transaction_commits(self):
        page = Page.objects.create(title="T", slug="commit")
        with override_settings(SEO_SUITE=CACHE_ON):
            before = cache_module._generation("testapp.page", page.pk)
            with transaction.atomic():
                page.title = "U"
                page.save()
                assert cache_module._generation("testapp.page", page.pk) == before
            assert cache_module._generation("testapp.page", page.pk) != before

    def test_rolled_back_save_does_not_bump(self):
        page = Page.objects.create(title="T", slug="rollback")
        with override_settings(SEO_SUITE=CACHE_ON):
            before = cache_module._generation("testapp.page", page.pk)
            with pytest.raises(RuntimeError), transaction.atomic():
                page.save()
                raise RuntimeError
            assert cache_module._generation("testapp.page", page.pk) == before


@pytest.mark.django_db
class TestOnlyInvalidatableObjectsAreCached:
    def test_plain_model_is_not_cached(self):
        group = Group.objects.create(name="g")
        with override_settings(SEO_SUITE=CACHE_ON):
            assert cache_module.make_key(Context(object=group, language="en")) is None

    def test_allowlisted_model_is_cached_and_invalidated_on_save(self, django_capture_on_commit_callbacks):
        provider_registry.register(_GroupNameProvider(), name="tests.group_name")
        group = Group.objects.create(name="Old name")
        settings = {**CACHE_ON, "OBJECT_MODELS": ["auth.Group"]}
        with override_settings(SEO_SUITE=settings):
            r = Resolver()
            ctx = Context(object=group, language="en")
            assert cache_module.make_key(ctx) is not None
            assert r.resolve(ctx).title == "Old name"
            group.name = "In memory"
            assert r.resolve(ctx).title == "Old name"  # served from cache
            group.name = "New name"
            with django_capture_on_commit_callbacks(execute=True):
                group.save()
            assert r.resolve(ctx).title == "New name"


@pytest.mark.django_db
class TestKeyIncludesRequest:
    @override_settings(ALLOWED_HOSTS=["a.example", "b.example"])
    def test_each_host_gets_its_own_canonical(self):
        page = Page.objects.create(title="T", slug="hosts")
        with override_settings(SEO_SUITE=CACHE_ON):
            r = Resolver()
            req_a = rf.get("/pages/hosts/", HTTP_HOST="a.example")
            req_b = rf.get("/pages/hosts/", HTTP_HOST="b.example")
            md_a = r.resolve(Context(request=req_a, object=page, language="en"))
            md_b = r.resolve(Context(request=req_b, object=page, language="en"))
        assert md_a.canonical_url == "https://a.example/pages/hosts/"
        assert md_b.canonical_url == "https://b.example/pages/hosts/"

    @override_settings(ALLOWED_HOSTS=["a.example"])
    def test_path_and_scheme_change_the_key(self):
        page = Page.objects.create(title="T", slug="paths")
        with override_settings(SEO_SUITE=CACHE_ON):
            keys = {
                cache_module.make_key(Context(request=rf.get(p, HTTP_HOST="a.example", secure=sec), object=page))
                for p, sec in [("/one/", False), ("/two/", False), ("/one/", True)]
            }
        assert len(keys) == 3
        assert all(len(k) < 250 for k in keys)


@pytest.mark.django_db
class TestUncacheableProvider:
    def test_nothing_is_written_while_an_uncacheable_provider_is_registered(self):
        provider_registry.register(_UncacheableProvider(), name="tests.uncacheable")
        page = Page.objects.create(title="T", slug="nocache")
        with override_settings(SEO_SUITE=CACHE_ON):
            ctx = Context(object=page, language="en")
            Resolver().resolve(ctx)
            assert cache_module.cache_get(cache_module.make_key(ctx)) is None
