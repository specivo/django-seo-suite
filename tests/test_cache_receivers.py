"""Which models get the cache invalidation receivers.

A ``post_delete`` receiver connected without a sender listens for every model,
and Django then refuses to delete any queryset with a single statement
(``Collector.can_fast_delete``). The receivers are therefore connected only for
models whose rows can carry SEO metadata: ``SeoModelMixin`` subclasses and the
models named in ``SEO_SUITE["OBJECT_MODELS"]``.
"""

import pytest
from django.contrib.sessions.models import Session
from django.db import connection, models
from django.db.models.deletion import Collector
from django.db.models.signals import post_delete, post_save
from django.test import override_settings
from django.test.utils import CaptureQueriesContext, isolate_apps
from django.utils import timezone

from seo_suite import cache as cache_module
from seo_suite.cache import invalidation as cache_invalidation
from seo_suite.providers.model_mixin import SeoModelMixin
from tests.testapp.models import Author, Listing, Page, Post

ALLOW_LISTING = {"OBJECT_MODELS": ["testapp.Listing"]}


def _our_receivers(signal, model) -> int:
    """How many of the suite's model-change receivers ``signal`` would call for ``model``."""
    live = signal._live_receivers(model)
    # Django 5.0+ returns (sync receivers, async receivers); 4.2 returns one list.
    sync_receivers = live[0] if isinstance(live, tuple) else live
    return sum(1 for receiver in sync_receivers if receiver is cache_module._on_model_change)


def _assert_single_delete(queryset) -> None:
    with CaptureQueriesContext(connection) as ctx:
        deleted, _ = queryset.delete()
    assert deleted > 0
    assert len(ctx.captured_queries) == 1, [q["sql"] for q in ctx.captured_queries]
    assert ctx.captured_queries[0]["sql"].lstrip().upper().startswith("DELETE")


@pytest.mark.django_db
class TestUnrelatedModelsKeepFastDeletes:
    def test_queryset_delete_of_an_unrelated_model_is_one_statement(self):
        Listing.objects.bulk_create([Listing(name=f"l{i}", slug=f"l{i}") for i in range(5)])
        _assert_single_delete(Listing.objects.all())

    def test_queryset_delete_of_a_django_contrib_model_is_one_statement(self):
        expire = timezone.now() + timezone.timedelta(days=1)
        Session.objects.bulk_create(
            [Session(session_key=f"key{i:036d}", session_data="x", expire_date=expire) for i in range(3)]
        )
        _assert_single_delete(Session.objects.all())

    def test_unrelated_model_has_no_listener(self):
        assert not post_delete.has_listeners(Listing)
        assert not post_save.has_listeners(Listing)
        assert Collector(using="default", origin=None).can_fast_delete(Listing.objects.all())

    def test_allowlisting_and_removing_a_model_restores_the_fast_path(self):
        with override_settings(SEO_SUITE=ALLOW_LISTING):
            assert _our_receivers(post_delete, Listing) == 1
            assert _our_receivers(post_save, Listing) == 1
        assert _our_receivers(post_delete, Listing) == 0
        assert _our_receivers(post_save, Listing) == 0
        Listing.objects.create(name="after", slug="after")
        _assert_single_delete(Listing.objects.all())


@pytest.mark.django_db
class TestSeoModelsStillInvalidate:
    def test_seo_model_has_one_receiver_per_signal(self):
        cache_module.connect_invalidation()  # idempotent: a second call adds nothing
        assert _our_receivers(post_save, Page) == 1
        assert _our_receivers(post_delete, Page) == 1

    def test_queryset_delete_of_a_seo_model_bumps_its_generation(self, django_capture_on_commit_callbacks):
        page = Page.objects.create(title="T", slug="qs-delete")
        before = cache_module._generation("testapp.page", page.pk)
        with django_capture_on_commit_callbacks(execute=True):
            Page.objects.filter(pk=page.pk).delete()
        assert cache_module._generation("testapp.page", page.pk) != before

    def test_instance_delete_of_a_seo_model_bumps_its_generation(self, django_capture_on_commit_callbacks):
        page = Page.objects.create(title="T", slug="obj-delete")
        pk = page.pk
        before = cache_module._generation("testapp.page", pk)
        with django_capture_on_commit_callbacks(execute=True):
            page.delete()
        assert cache_module._generation("testapp.page", pk) != before

    def test_cascade_from_an_unrelated_model_bumps_the_seo_model(self, django_capture_on_commit_callbacks):
        author = Author.objects.create(name="A")
        post = Post.objects.create(title="T", slug="cascade", author=author)
        before = cache_module._generation("testapp.post", post.pk)
        with django_capture_on_commit_callbacks(execute=True):
            Author.objects.filter(pk=author.pk).delete()
        assert not Post.objects.filter(pk=post.pk).exists()
        assert cache_module._generation("testapp.post", post.pk) != before

    def test_save_of_a_seo_model_bumps_its_generation(self, django_capture_on_commit_callbacks):
        page = Page.objects.create(title="T", slug="save")
        before = cache_module._generation("testapp.page", page.pk)
        with django_capture_on_commit_callbacks(execute=True):
            page.save()
        assert cache_module._generation("testapp.page", page.pk) != before


@pytest.mark.django_db
class TestAllowlistedModelsStillInvalidate:
    def test_save_of_an_allowlisted_model_bumps_its_generation(self, django_capture_on_commit_callbacks):
        listing = Listing.objects.create(name="L", slug="save")
        with override_settings(SEO_SUITE=ALLOW_LISTING):
            before = cache_module._generation("testapp.listing", listing.pk)
            with django_capture_on_commit_callbacks(execute=True):
                listing.save()
            assert cache_module._generation("testapp.listing", listing.pk) != before

    def test_queryset_delete_of_an_allowlisted_model_bumps_its_generation(self, django_capture_on_commit_callbacks):
        listing = Listing.objects.create(name="L", slug="delete")
        with override_settings(SEO_SUITE=ALLOW_LISTING):
            before = cache_module._generation("testapp.listing", listing.pk)
            with django_capture_on_commit_callbacks(execute=True):
                Listing.objects.filter(pk=listing.pk).delete()
            assert cache_module._generation("testapp.listing", listing.pk) != before

    def test_a_non_iterable_allowlist_does_not_break_startup_or_saves(self, django_capture_on_commit_callbacks):
        with override_settings(SEO_SUITE={"OBJECT_MODELS": 5}):
            cache_module.connect_invalidation()  # what ready() runs
            assert _our_receivers(post_delete, Page) == 1
            assert _our_receivers(post_delete, Listing) == 0
            with django_capture_on_commit_callbacks(execute=True):
                Listing.objects.create(name="L", slug="non-iterable").save()

    def test_invalid_allowlist_entries_do_not_break_settings_changes(self):
        with override_settings(SEO_SUITE={"OBJECT_MODELS": [None, 5, "testapp.Listing", "nope.Missing"]}):
            assert _our_receivers(post_delete, Listing) == 1
        assert _our_receivers(post_delete, Listing) == 0

    def test_a_plain_string_allowlist_is_read_as_one_entry(self):
        with override_settings(SEO_SUITE={"OBJECT_MODELS": "testapp.Listing"}):
            assert _our_receivers(post_delete, Listing) == 1
        assert _our_receivers(post_delete, Listing) == 0


class TestModelsDefinedAfterStartup:
    """``class_prepared`` covers models created after ``ready()`` (tests, dynamic models)."""

    @isolate_apps("tests.testapp")
    def test_a_late_seo_model_gets_the_receivers(self):
        class LateSeoModel(SeoModelMixin, models.Model):
            title = models.CharField(max_length=10)

            class Meta:
                app_label = "testapp"

        try:
            assert _our_receivers(post_delete, LateSeoModel) == 1
            assert _our_receivers(post_save, LateSeoModel) == 1
        finally:
            cache_module._disconnect_model(LateSeoModel)

    @isolate_apps("tests.testapp")
    def test_a_late_subclass_of_an_abstract_seo_base_gets_the_receivers(self):
        class AbstractBase(SeoModelMixin, models.Model):
            title = models.CharField(max_length=10)

            class Meta:
                abstract = True
                app_label = "testapp"

        class Concrete(AbstractBase):
            class Meta:
                app_label = "testapp"

        try:
            assert _our_receivers(post_delete, Concrete) == 1
        finally:
            cache_module._disconnect_model(Concrete)

    @isolate_apps("tests.testapp")
    def test_a_late_proxy_of_a_seo_model_gets_the_receivers(self):
        class LateParent(SeoModelMixin, models.Model):
            title = models.CharField(max_length=10)

            class Meta:
                app_label = "testapp"

        class LateProxy(LateParent):
            class Meta:
                proxy = True
                app_label = "testapp"

        try:
            assert _our_receivers(post_delete, LateProxy) == 1
        finally:
            cache_module._disconnect_model(LateParent)
            cache_module._disconnect_model(LateProxy)

    @isolate_apps("tests.testapp")
    def test_a_late_plain_model_gets_no_receiver(self):
        class LatePlain(models.Model):
            name = models.CharField(max_length=10)

            class Meta:
                app_label = "testapp"

        assert not post_delete.has_listeners(LatePlain)
        assert not post_save.has_listeners(LatePlain)

    def test_historical_models_rendered_by_migrations_are_not_kept(self):
        from django.apps import apps
        from django.db.migrations.state import ProjectState

        before = set(cache_module._connected_models)
        rendered = ProjectState.from_apps(apps).apps  # renders a historical Page (still a SeoModelMixin subclass)
        assert rendered.get_model("testapp", "page") is not None
        assert set(cache_module._connected_models) == before

    def test_an_error_while_connecting_a_late_model_is_logged_not_raised(self, monkeypatch, caplog):
        def boom(model, allow):
            raise RuntimeError("broken")

        monkeypatch.setattr(cache_invalidation, "_wants_receivers", boom)
        with isolate_apps("tests.testapp"):

            class LateBroken(models.Model):
                class Meta:
                    app_label = "testapp"

        assert "could not connect cache invalidation" in caplog.text
        assert not post_delete.has_listeners(LateBroken)
