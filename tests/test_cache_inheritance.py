"""Cache invalidation across proxy models and multi-table inheritance.

Keys and counters use the concrete model's label, so a proxy and its concrete
model expire together. A save or delete of a multi-table child also expires its
parents, and a parent's save expires the children that share its primary key.
"""

import pytest
from django.apps import apps
from django.db import models
from django.db.models.options import Options
from django.db.models.signals import post_delete, post_save
from django.test import override_settings
from django.test.utils import isolate_apps

from seo_suite import cache as cache_module
from seo_suite.providers import Context
from seo_suite.providers.model_mixin import SeoModelMixin
from seo_suite.resolver import Resolver
from tests.testapp.models import (
    Bistro,
    Kiosk,
    Listing,
    ListingProxy,
    Note,
    Page,
    PageProxy,
    Place,
    Restaurant,
    SeoNote,
    Theatre,
    Venue,
)

CACHE_ON = {"CACHE_TTL": 300, "DEFAULTS": {"robots": "index,follow"}}


def _our_receivers(signal, model) -> int:
    live = signal._live_receivers(model)
    # Django 5.0+ returns (sync receivers, async receivers); 4.2 returns one list.
    sync_receivers = live[0] if isinstance(live, tuple) else live
    return sum(1 for receiver in sync_receivers if receiver is cache_module._on_model_change)


def _gen(label, pk):
    return cache_module._generation(label, pk)


def _counter_exists(label, pk) -> bool:
    return cache_module._cache().get(cache_module._generation_key(label, pk)) is not None


@pytest.mark.django_db
class TestProxyKeys:
    def test_proxy_and_concrete_instances_share_one_key(self):
        page = Page.objects.create(title="T", slug="shared")
        proxy = PageProxy.objects.get(pk=page.pk)
        with override_settings(SEO_SUITE=CACHE_ON):
            key = cache_module.make_key(Context(object=page, language="en"))
            assert cache_module.make_key(Context(object=proxy, language="en")) == key
        assert ":testapp.page:" in key
        assert "pageproxy" not in key

    def test_save_through_the_concrete_model_expires_an_entry_cached_for_the_proxy(
        self, django_capture_on_commit_callbacks
    ):
        page = Page.objects.create(title="Before", slug="via-concrete")
        with override_settings(SEO_SUITE=CACHE_ON):
            r = Resolver()
            assert r.resolve(Context(object=PageProxy.objects.get(pk=page.pk), language="en")).title == "Before"
            page.title = "After"
            with django_capture_on_commit_callbacks(execute=True):
                page.save()
            assert r.resolve(Context(object=PageProxy.objects.get(pk=page.pk), language="en")).title == "After"

    def test_save_through_the_proxy_expires_an_entry_cached_for_the_concrete_model(
        self, django_capture_on_commit_callbacks
    ):
        page = Page.objects.create(title="Before", slug="via-proxy")
        with override_settings(SEO_SUITE=CACHE_ON):
            r = Resolver()
            assert r.resolve(Context(object=page, language="en")).title == "Before"
            proxy = PageProxy.objects.get(pk=page.pk)
            proxy.title = "After"
            with django_capture_on_commit_callbacks(execute=True):
                proxy.save()
            assert r.resolve(Context(object=Page.objects.get(pk=page.pk), language="en")).title == "After"

    def test_queryset_delete_through_the_proxy_bumps_the_concrete_counter(self, django_capture_on_commit_callbacks):
        page = Page.objects.create(title="T", slug="proxy-delete")
        before = _gen("testapp.page", page.pk)
        with django_capture_on_commit_callbacks(execute=True):
            PageProxy.objects.filter(pk=page.pk).delete()
        assert _gen("testapp.page", page.pk) != before

    def test_invalidate_by_proxy_label_bumps_the_concrete_counter(self, django_capture_on_commit_callbacks):
        page = Page.objects.create(title="T", slug="by-label")
        before = _gen("testapp.page", page.pk)
        with django_capture_on_commit_callbacks(execute=True):
            cache_module.invalidate("testapp.PageProxy", page.pk)
        assert _gen("testapp.page", page.pk) != before
        assert not _counter_exists("testapp.pageproxy", page.pk)


@pytest.mark.django_db
class TestProxyAllowlist:
    def test_an_allowlisted_concrete_model_saved_through_its_proxy_is_invalidated(
        self, django_capture_on_commit_callbacks
    ):
        listing = Listing.objects.create(name="L", slug="allow-concrete")
        with override_settings(SEO_SUITE={**CACHE_ON, "OBJECT_MODELS": ["testapp.Listing"]}):
            assert _our_receivers(post_save, ListingProxy) == 1
            assert _our_receivers(post_delete, ListingProxy) == 1
            proxy = ListingProxy.objects.get(pk=listing.pk)
            assert cache_module.is_allowlisted("testapp.listingproxy")
            assert cache_module.make_key(Context(object=proxy, language="en")) is not None
            before = _gen("testapp.listing", listing.pk)
            with django_capture_on_commit_callbacks(execute=True):
                proxy.save()
            assert _gen("testapp.listing", listing.pk) != before

    def test_an_allowlisted_proxy_is_invalidated_by_a_save_through_the_concrete_model(
        self, django_capture_on_commit_callbacks
    ):
        listing = Listing.objects.create(name="L", slug="allow-proxy")
        with override_settings(SEO_SUITE={**CACHE_ON, "OBJECT_MODELS": ["testapp.ListingProxy"]}):
            assert _our_receivers(post_save, Listing) == 1
            proxy = ListingProxy.objects.get(pk=listing.pk)
            assert cache_module.make_key(Context(object=proxy, language="en")) is not None
            assert cache_module.is_allowlisted("testapp.listing")
            before = _gen("testapp.listing", listing.pk)
            with django_capture_on_commit_callbacks(execute=True):
                listing.save()
            assert _gen("testapp.listing", listing.pk) != before
        assert _our_receivers(post_save, Listing) == 0
        assert _our_receivers(post_save, ListingProxy) == 0

    def test_a_proxy_that_adds_the_mixin_connects_its_plain_concrete_model(self, django_capture_on_commit_callbacks):
        note = Note.objects.create(title="Before")
        assert _our_receivers(post_save, Note) == 1
        with override_settings(SEO_SUITE=CACHE_ON):
            r = Resolver()
            assert r.resolve(Context(object=SeoNote.objects.get(pk=note.pk), language="en")).title == "Before"
            note.title = "After"
            with django_capture_on_commit_callbacks(execute=True):
                note.save()
            assert r.resolve(Context(object=SeoNote.objects.get(pk=note.pk), language="en")).title == "After"


@pytest.mark.django_db
class TestMultiTableInheritance:
    def test_a_child_save_expires_the_entry_cached_for_its_parent(self, django_capture_on_commit_callbacks):
        restaurant = Restaurant.objects.create(title="Before")
        with override_settings(SEO_SUITE=CACHE_ON):
            r = Resolver()
            assert r.resolve(Context(object=Place.objects.get(pk=restaurant.pk), language="en")).title == "Before"
            restaurant.title = "After"
            with django_capture_on_commit_callbacks(execute=True):
                restaurant.save()
            assert r.resolve(Context(object=Place.objects.get(pk=restaurant.pk), language="en")).title == "After"

    def test_a_parent_save_expires_the_entry_cached_for_its_child(self, django_capture_on_commit_callbacks):
        restaurant = Restaurant.objects.create(title="Before")
        with override_settings(SEO_SUITE=CACHE_ON):
            r = Resolver()
            assert r.resolve(Context(object=restaurant, language="en")).title == "Before"
            place = Place.objects.get(pk=restaurant.pk)
            place.title = "After"
            with django_capture_on_commit_callbacks(execute=True):
                place.save()
            assert r.resolve(Context(object=Restaurant.objects.get(pk=restaurant.pk), language="en")).title == "After"

    def test_a_child_delete_that_keeps_its_parent_bumps_the_parent(self, django_capture_on_commit_callbacks):
        theatre = Theatre.objects.create(name="T")
        pk = theatre.pk
        with override_settings(SEO_SUITE={"OBJECT_MODELS": ["testapp.Venue"]}):
            before = _gen("testapp.venue", pk)
            with django_capture_on_commit_callbacks(execute=True):
                theatre.delete(keep_parents=True)  # no post_delete for the Venue row
            assert Venue.objects.filter(pk=pk).exists()
            assert _gen("testapp.venue", pk) != before

    def test_three_levels_share_one_primary_key(self, django_capture_on_commit_callbacks):
        bistro = Bistro.objects.create(title="T")
        pk = bistro.pk
        before = {label: _gen(label, pk) for label in ("testapp.place", "testapp.restaurant", "testapp.bistro")}
        with django_capture_on_commit_callbacks(execute=True):
            bistro.save()
        assert all(_gen(label, pk) != value for label, value in before.items())
        before = _gen("testapp.bistro", pk)
        with django_capture_on_commit_callbacks(execute=True):
            Place.objects.get(pk=pk).save()
        assert _gen("testapp.bistro", pk) != before

    def test_a_parent_save_only_increments_child_counters_that_exist(self, django_capture_on_commit_callbacks):
        place = Place.objects.create(title="No restaurant row")
        with django_capture_on_commit_callbacks(execute=True):
            place.save()
        assert _counter_exists("testapp.place", place.pk)
        assert not _counter_exists("testapp.restaurant", place.pk)
        assert not _counter_exists("testapp.bistro", place.pk)

    def test_a_hidden_parent_link_still_connects_the_parent(self, django_capture_on_commit_callbacks):
        kiosk = Kiosk.objects.create(name="K")
        with override_settings(SEO_SUITE={"OBJECT_MODELS": ["testapp.Kiosk"]}):
            assert _our_receivers(post_save, Venue) == 1
            before = _gen("testapp.kiosk", kiosk.pk)
            with django_capture_on_commit_callbacks(execute=True):
                Venue.objects.get(pk=kiosk.pk).save()
            assert _gen("testapp.kiosk", kiosk.pk) != before

    def test_an_allowlisted_parent_is_expired_by_a_save_of_its_plain_child(self, django_capture_on_commit_callbacks):
        theatre = Theatre.objects.create(name="T")
        with override_settings(SEO_SUITE={"OBJECT_MODELS": ["testapp.Venue"]}):
            assert _our_receivers(post_save, Theatre) == 1
            before = _gen("testapp.venue", theatre.pk)
            with django_capture_on_commit_callbacks(execute=True):
                theatre.save()
            assert _gen("testapp.venue", theatre.pk) != before
            assert not _counter_exists("testapp.theatre", theatre.pk)  # not cached, so no counter

    def test_an_allowlisted_child_is_expired_by_a_save_of_its_plain_parent(self, django_capture_on_commit_callbacks):
        theatre = Theatre.objects.create(name="T")
        with override_settings(SEO_SUITE={"OBJECT_MODELS": ["testapp.Theatre"]}):
            assert _our_receivers(post_save, Venue) == 1
            venue = Venue.objects.get(pk=theatre.pk)
            before = _gen("testapp.theatre", theatre.pk)
            with django_capture_on_commit_callbacks(execute=True):
                venue.save()
            assert _gen("testapp.theatre", theatre.pk) != before
            assert not _counter_exists("testapp.venue", theatre.pk)
        assert _our_receivers(post_save, Venue) == 0
        assert _our_receivers(post_save, Theatre) == 0


class TestNoReverseRelationsAreRead:
    """Reading reverse relations before ``apps.ready`` caches an incomplete relation tree.

    Django keeps that tree for the life of the process, so models registered
    later by another app's ``ready()`` would lose their cascades.
    """

    def test_connecting_and_invalidating_never_build_the_relation_tree(self, monkeypatch):
        def forbidden(self):
            raise AssertionError("reverse relations were read")

        all_models = apps.get_models()
        for model in all_models:
            model._meta._expire_cache(forward=False)
        monkeypatch.setattr(Options, "_populate_directed_relation_graph", forbidden)
        try:
            cache_module.connect_invalidation()
            for model in all_models:
                cache_module._wants_receivers(model, cache_module._cached_labels)
            cache_module._invalidation_identities(Bistro(pk=1, place_ptr_id=1, restaurant_ptr_id=1))
            assert all("_relation_tree" not in model._meta.__dict__ for model in all_models)
        finally:
            monkeypatch.undo()
            for model in all_models:
                model._meta._expire_cache(forward=False)


class TestLateModels:
    @isolate_apps("tests.testapp")
    def test_a_late_cached_child_connects_its_plain_parent(self):
        class LatePlainParent(models.Model):
            class Meta:
                app_label = "testapp"

        class LateSeoChild(SeoModelMixin, LatePlainParent):
            class Meta:
                app_label = "testapp"

        try:
            assert _our_receivers(post_save, LateSeoChild) == 1
            assert _our_receivers(post_save, LatePlainParent) == 1
        finally:
            cache_module._disconnect_model(LateSeoChild)
            cache_module._disconnect_model(LatePlainParent)
