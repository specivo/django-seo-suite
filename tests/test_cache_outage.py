"""A cache outage after commit is logged, not raised.

Invalidation runs on commit, after the data is written. If the cache backend
fails then, raising would make a save that succeeded look like it failed.
"""

import logging

import pytest
from django.core.cache.backends.base import BaseCache
from django.db import transaction
from django.test import override_settings

from seo_suite import cache as cache_module
from tests.testapp.models import Page, Restaurant


class BrokenCache(BaseCache):
    """A cache backend whose server is down: every call raises."""

    def __init__(self, location, params):
        super().__init__(params)

    def _down(self, *args, **kwargs):
        raise ConnectionError("cache server is down")

    add = get = set = delete = incr = touch = clear = has_key = _down


BROKEN = {
    "CACHES": {
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
        "broken": {"BACKEND": "tests.test_cache_outage.BrokenCache"},
    },
    "SEO_SUITE": {"CACHE_TTL": 300, "CACHE_BACKEND": "broken"},
}


def _logged_failure(caplog) -> bool:
    return any(
        record.name == "seo_suite" and record.levelno == logging.ERROR and "cache invalidation failed" in record.message
        for record in caplog.records
    )


@pytest.fixture
def broken_cache():
    with override_settings(**BROKEN):
        yield


@pytest.mark.django_db
@pytest.mark.usefixtures("broken_cache")
class TestOutageOnCommitCallbacks:
    def test_a_save_succeeds_and_the_failure_is_logged(self, django_capture_on_commit_callbacks, caplog):
        page = Page.objects.create(title="T", slug="outage-save")
        page.title = "U"
        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            page.save()
        assert callbacks  # the bump was scheduled and ran
        assert Page.objects.get(pk=page.pk).title == "U"
        assert _logged_failure(caplog)

    def test_a_delete_succeeds(self, django_capture_on_commit_callbacks, caplog):
        restaurant = Restaurant.objects.create(title="T")
        with django_capture_on_commit_callbacks(execute=True):
            restaurant.delete()
        assert not Restaurant.objects.exists()
        assert _logged_failure(caplog)

    @pytest.mark.parametrize(
        "call",
        [
            lambda: cache_module.invalidate("testapp.page", 1),
            lambda: cache_module.invalidate_paths(),
            lambda: cache_module.invalidate_robots(1),
        ],
        ids=["object", "paths", "robots"],
    )
    def test_every_counter_bump_is_isolated(self, call, django_capture_on_commit_callbacks, caplog):
        with django_capture_on_commit_callbacks(execute=True):
            call()
        assert _logged_failure(caplog)


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("broken_cache")
class TestOutageAfterARealCommit:
    def test_atomic_block_exits_cleanly(self, caplog):
        with transaction.atomic():
            page = Page.objects.create(title="T", slug="outage-commit")
        assert Page.objects.filter(pk=page.pk).exists()
        assert _logged_failure(caplog)

    def test_outside_a_transaction_the_save_does_not_raise(self, caplog):
        Page.objects.create(title="T", slug="outage-autocommit")  # on_commit runs the bump immediately
        assert _logged_failure(caplog)


@pytest.mark.django_db
class TestReceiverErrorsAreIsolated:
    def test_a_bug_while_collecting_identities_does_not_fail_the_save(self, monkeypatch, caplog):
        def boom(instance):
            raise RuntimeError("broken")

        monkeypatch.setattr(cache_module, "_invalidation_identities", boom)
        page = Page.objects.create(title="T", slug="receiver-bug")
        assert Page.objects.filter(pk=page.pk).exists()
        assert "could not invalidate cached metadata" in caplog.text
