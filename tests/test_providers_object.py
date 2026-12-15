"""ObjectProvider (seo_suite.contrib.seoobject) — GenericFK + allowlist gating."""

import pytest
from django.apps import apps as _apps
from django.test import override_settings

from seo_suite.providers import Context
from tests.db_features import SUPPORTS_CONDITIONAL_UNIQUE, needs_conditional_unique

if not _apps.is_installed("seo_suite.contrib.seoobject"):
    pytest.skip("seoobject contrib app not installed", allow_module_level=True)

pytestmark = pytest.mark.django_db


@pytest.fixture
def SeoObject():
    from seo_suite.contrib.seoobject.models import SeoObject

    return SeoObject


@pytest.fixture
def provider():
    from seo_suite.contrib.seoobject.provider import ObjectProvider

    return ObjectProvider()


def _make_seoobject(SeoObject, obj, **kwargs):
    from django.contrib.contenttypes.models import ContentType

    return SeoObject.objects.create(
        content_type=ContentType.objects.get_for_model(obj),
        object_id=obj.pk,
        **kwargs,
    )


class TestAllowlistGating:
    def test_not_allowlisted_returns_none_without_query(self, provider, django_assert_num_queries):
        from tests.testapp.models import Category

        cat = Category.objects.create(name="X")
        # No OBJECT_MODELS configured -> provider must not hit the DB.
        with django_assert_num_queries(0):
            assert provider.provide(Context(object=cat)) is None

    def test_allowlisted_model_resolves(self, SeoObject, provider):
        from tests.testapp.models import Category

        cat = Category.objects.create(name="X")
        _make_seoobject(SeoObject, cat, title="Override Title")
        with override_settings(SEO_SUITE={"OBJECT_MODELS": ["testapp.category"]}):
            md = provider.provide(Context(object=cat, language="en"))
        assert md.title == "Override Title"

    def test_a_proxy_of_an_allowlisted_model_gets_the_rows_of_its_concrete_model(self, SeoObject, provider):
        from tests.testapp.models import Listing, ListingProxy

        listing = Listing.objects.create(name="X", slug="x")
        _make_seoobject(SeoObject, listing, title="Override Title")
        proxy = ListingProxy.objects.get(pk=listing.pk)
        with override_settings(SEO_SUITE={"OBJECT_MODELS": ["testapp.Listing"]}):
            assert provider.provide(Context(object=proxy, language="en")).title == "Override Title"
        with override_settings(SEO_SUITE={"OBJECT_MODELS": ["testapp.ListingProxy"]}):
            assert provider.provide(Context(object=listing, language="en")).title == "Override Title"

    def test_allowlist_case_insensitive(self, SeoObject, provider):
        from tests.testapp.models import Category

        cat = Category.objects.create(name="X")
        _make_seoobject(SeoObject, cat, title="T")
        with override_settings(SEO_SUITE={"OBJECT_MODELS": ["testapp.Category"]}):
            md = provider.provide(Context(object=cat, language="en"))
        assert md.title == "T"


class TestObjectMatch:
    def test_no_row_returns_none(self, provider):
        from tests.testapp.models import Category

        cat = Category.objects.create(name="X")
        with override_settings(SEO_SUITE={"OBJECT_MODELS": ["testapp.category"]}):
            assert provider.provide(Context(object=cat)) is None

    def test_none_object_returns_none(self, provider):
        with override_settings(SEO_SUITE={"OBJECT_MODELS": ["testapp.category"]}):
            assert provider.provide(Context(object=None)) is None


class TestProviderRegisteredAtStartup:
    def test_objectprovider_in_registry(self):
        from seo_suite.providers.registry import provider_registry

        names = [type(p).__name__ for p in provider_registry.get_all()]
        assert "ObjectProvider" in names


class TestRuleEditsInvalidateCache:
    CACHE_ON = {"CACHE_TTL": 300, "OBJECT_MODELS": ["testapp.category"]}

    def test_saving_and_deleting_a_rule_changes_the_next_resolution(
        self, SeoObject, django_capture_on_commit_callbacks
    ):
        from seo_suite.resolver import Resolver
        from tests.testapp.models import Category

        cat = Category.objects.create(name="Base name")
        with override_settings(SEO_SUITE=self.CACHE_ON):
            r = Resolver()
            ctx = Context(object=cat, language="en")
            assert r.resolve(ctx).meta_description is None

            with django_capture_on_commit_callbacks(execute=True):
                row = _make_seoobject(SeoObject, cat, description="From rule")
            assert r.resolve(ctx).meta_description == "From rule"

            row.description = "Edited rule"
            with django_capture_on_commit_callbacks(execute=True):
                row.save()
            assert r.resolve(ctx).meta_description == "Edited rule"

            with django_capture_on_commit_callbacks(execute=True):
                row.delete()
            assert r.resolve(ctx).meta_description is None


def _drop_all_sites_constraint():
    """Drop the partial unique index inside the test transaction (rolled back afterwards).

    MySQL and MariaDB never created the index.
    """
    from django.db import connection

    if not SUPPORTS_CONDITIONAL_UNIQUE:
        return
    with connection.cursor() as cursor:
        cursor.execute(f"DROP INDEX {connection.ops.quote_name('seoobject_unique_object_lang_all_sites')}")


class TestAllSitesUniqueness:
    def test_duplicate_all_sites_rule_fails_full_clean(self, SeoObject):
        from django.contrib.contenttypes.models import ContentType
        from django.core.exceptions import ValidationError

        from tests.testapp.models import Category

        cat = Category.objects.create(name="X")
        _make_seoobject(SeoObject, cat, language="en")
        dup = SeoObject(content_type=ContentType.objects.get_for_model(cat), object_id=cat.pk, language="en")
        with pytest.raises(ValidationError):
            dup.full_clean()

    @needs_conditional_unique
    def test_duplicate_all_sites_rule_fails_in_the_database(self, SeoObject):
        from django.db import IntegrityError, transaction

        from tests.testapp.models import Category

        cat = Category.objects.create(name="X")
        _make_seoobject(SeoObject, cat)
        with pytest.raises(IntegrityError), transaction.atomic():
            _make_seoobject(SeoObject, cat)

    def test_other_language_or_a_site_is_still_accepted(self, SeoObject):
        from django.contrib.contenttypes.models import ContentType

        from tests.testapp.models import Category

        cat = Category.objects.create(name="X")
        ct = ContentType.objects.get_for_model(cat)
        _make_seoobject(SeoObject, cat)
        for kwargs in ({"language": "en"}, {"site_id": 3}):
            row = SeoObject(content_type=ct, object_id=cat.pk, **kwargs)
            row.full_clean()
            row.save()
        assert SeoObject.objects.filter(object_id=cat.pk).count() == 3


class TestMigrationDuplicateCheck:
    @staticmethod
    def _run(apps):
        import importlib
        from types import SimpleNamespace

        from django.db import connection

        module = importlib.import_module("seo_suite.contrib.seoobject.migrations.0002_unique_all_sites_rules")
        return module.check_duplicate_all_sites_rules(apps, SimpleNamespace(connection=connection))

    def test_clean_data_passes(self, SeoObject):
        from django.apps import apps

        from tests.testapp.models import Category

        cat = Category.objects.create(name="X")
        _make_seoobject(SeoObject, cat)
        _make_seoobject(SeoObject, cat, language="en")
        _make_seoobject(SeoObject, cat, site_id=2)
        assert self._run(apps) is None

    def test_duplicates_stop_the_migration_with_a_list(self, SeoObject):
        from django.apps import apps

        from tests.testapp.models import Category

        _drop_all_sites_constraint()
        cat = Category.objects.create(name="X")
        other = Category.objects.create(name="Y")
        _make_seoobject(SeoObject, cat, language="en")
        _make_seoobject(SeoObject, cat, language="en")
        _make_seoobject(SeoObject, other)
        with pytest.raises(RuntimeError) as excinfo:
            self._run(apps)
        message = str(excinfo.value)
        assert f"content_type=testapp.category object_id={cat.pk} language='en': 2 rows" in message
        assert f"object_id={other.pk} " not in message
        assert "run migrate again" in message
        assert SeoObject.objects.filter(object_id=cat.pk).count() == 2  # nothing deleted


class TestNonIntegerPrimaryKey:
    SETTINGS = {"OBJECT_MODELS": ["testapp.externaldocument"]}

    def test_uuid_key_returns_none_without_query(self, provider, django_assert_num_queries):
        from tests.testapp.models import ExternalDocument

        doc = ExternalDocument.objects.create(name="Doc")
        with override_settings(SEO_SUITE=self.SETTINGS), django_assert_num_queries(0):
            assert provider.provide(Context(object=doc, language="en")) is None

    def test_uuid_key_resolves_without_error_log(self, caplog):
        import logging

        from seo_suite.resolver import Resolver
        from tests.testapp.models import ExternalDocument

        doc = ExternalDocument.objects.create(name="Doc")
        for ttl in (0, 300):
            with override_settings(SEO_SUITE={**self.SETTINGS, "CACHE_TTL": ttl}), caplog.at_level(logging.ERROR):
                result = Resolver().resolve(Context(object=doc, language="en"))
            assert result is not None
        assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []

    def test_string_key_resolves_without_error_log(self, provider, caplog, django_assert_num_queries):
        # A string key used to raise ValueError inside the provider on every
        # request; _safe_provide swallowed it and logged an exception each time.
        import logging

        from seo_suite.resolver import Resolver
        from tests.testapp.models import ExternalCode

        code = ExternalCode.objects.create(code="slug-key", name="Code")
        with override_settings(SEO_SUITE={"OBJECT_MODELS": ["testapp.externalcode"]}):
            with django_assert_num_queries(0):
                assert provider.provide(Context(object=code)) is None
            with caplog.at_level(logging.ERROR):
                assert Resolver().resolve(Context(object=code, language="en")) is not None
        assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


class TestSharedSpecificity:
    def test_both_providers_use_rule_specificity(self, SeoObject, provider):
        from seo_suite.contrib.base import rule_specificity
        from tests.testapp.models import Category

        cat = Category.objects.create(name="X")
        _make_seoobject(SeoObject, cat, title="All")
        _make_seoobject(SeoObject, cat, title="Site 7", site_id=7)
        _make_seoobject(SeoObject, cat, title="Site 7 en", site_id=7, language="en")
        assert [rule_specificity(r, 7, "en") for r in SeoObject.objects.order_by("id")] == [0, 2, 3]
        with override_settings(SEO_SUITE={"OBJECT_MODELS": ["testapp.category"]}):
            assert provider.provide(Context(object=cat, site_id=7, language="en")).title == "Site 7 en"
            assert provider.provide(Context(object=cat, site_id=7, language="th")).title == "Site 7"
