"""PathProvider (seo_suite.contrib.seopath) resolution + specificity."""

import importlib

import pytest
from django.apps import apps as _apps

from seo_suite.providers import Context
from seo_suite.resolver import Resolver
from tests.db_features import drop_partial_unique, migrate, migrate_to_latest, restore_partial_unique

if not _apps.is_installed("seo_suite.contrib.seopath"):
    pytest.skip("seopath contrib app not installed", allow_module_level=True)

pytestmark = pytest.mark.django_db


@pytest.fixture
def SeoPath():
    from seo_suite.contrib.seopath.models import SeoPath

    return SeoPath


@pytest.fixture
def provider():
    from seo_suite.contrib.seopath.provider import PathProvider

    return PathProvider()


class TestPathMatch:
    def test_matches_by_path(self, SeoPath, provider):
        SeoPath.objects.create(path="/about/", title="About Us", description="d")
        md = provider.provide(Context(path="/about/", language="en"))
        assert md.title == "About Us"
        assert md.meta_description == "d"

    def test_no_match_returns_none(self, provider):
        assert provider.provide(Context(path="/missing/", language="en")) is None

    def test_no_path_returns_none(self, provider):
        assert provider.provide(Context(path=None)) is None


class TestSpecificity:
    def test_language_specific_beats_global(self, SeoPath, provider):
        SeoPath.objects.create(path="/p/", title="Global", language="")
        SeoPath.objects.create(path="/p/", title="English", language="en")
        md = provider.provide(Context(path="/p/", language="en"))
        assert md.title == "English"

    def test_site_specific_beats_global(self, SeoPath, provider):
        SeoPath.objects.create(path="/p/", title="AllSites", site_id=None)
        SeoPath.objects.create(path="/p/", title="Site5", site_id=5)
        md = provider.provide(Context(path="/p/", site_id=5, language=""))
        assert md.title == "Site5"

    def test_other_site_falls_back_to_global(self, SeoPath, provider):
        SeoPath.objects.create(path="/p/", title="AllSites", site_id=None)
        SeoPath.objects.create(path="/p/", title="Site5", site_id=5)
        md = provider.provide(Context(path="/p/", site_id=9, language=""))
        assert md.title == "AllSites"


class TestExtraJsonLd:
    def test_extra_jsonld_passed_through(self, SeoPath, provider):
        SeoPath.objects.create(path="/p/", extra_jsonld=[{"@type": "WebPage", "name": "x"}])
        md = provider.provide(Context(path="/p/"))
        assert md.jsonld == [{"@type": "WebPage", "name": "x"}]


class TestResolverIntegration:
    def test_path_layer_below_object(self, SeoPath):
        # Registered at app startup; resolver should include it under object/view.
        SeoPath.objects.create(path="/p/", title="FromPath", robots="noindex")

        class _Obj:
            def get_seo_metadata(self, context):
                from seo_suite.metadata import SeoMetadata

                return SeoMetadata.partial(title="FromObject")

        r = Resolver()
        result = r.resolve(Context(path="/p/", object=_Obj()))
        assert result.title == "FromObject"  # object beats path
        assert result.robots == "noindex"  # path field survives

    def test_path_only_resolution(self, SeoPath):
        SeoPath.objects.create(path="/solo/", title="Solo")
        r = Resolver()
        result = r.resolve(Context(path="/solo/"))
        assert result.title == "Solo"


class TestProviderRegisteredAtStartup:
    def test_pathprovider_in_registry(self):
        from seo_suite.providers.registry import provider_registry

        names = [type(p).__name__ for p in provider_registry.get_all()]
        assert "PathProvider" in names


class TestRuleEditsInvalidateCache:
    CACHE_ON = {"CACHE_TTL": 300}

    def test_saving_and_deleting_a_rule_changes_the_next_resolution(
        self, SeoPath, django_capture_on_commit_callbacks
    ):
        from django.test import override_settings

        from tests.testapp.models import Page

        page = Page.objects.create(title="Page title", slug="served")
        with override_settings(SEO_SUITE=self.CACHE_ON):
            r = Resolver()
            ctx = Context(object=page, path="/pages/served/", language="en")
            assert r.resolve(ctx).meta_description is None

            with django_capture_on_commit_callbacks(execute=True):
                row = SeoPath.objects.create(path="/pages/served/", description="From path rule")
            assert r.resolve(ctx).meta_description == "From path rule"

            row.description = "Edited path rule"
            with django_capture_on_commit_callbacks(execute=True):
                row.save()
            assert r.resolve(ctx).meta_description == "Edited path rule"

            with django_capture_on_commit_callbacks(execute=True):
                row.delete()
            assert r.resolve(ctx).meta_description is None


class TestAllSitesUniqueness:
    def test_duplicate_all_sites_rule_fails_full_clean(self, SeoPath):
        from django.core.exceptions import ValidationError

        SeoPath.objects.create(path="/a/", language="en")
        with pytest.raises(ValidationError):
            SeoPath(path="/a/", language="en").full_clean()

    def test_duplicate_all_sites_rule_fails_in_the_database(self, SeoPath):
        from django.db import IntegrityError, transaction

        SeoPath.objects.create(path="/a/")
        with pytest.raises(IntegrityError), transaction.atomic():
            SeoPath.objects.create(path="/a/")

    def test_other_language_or_a_site_is_still_accepted(self, SeoPath):
        SeoPath.objects.create(path="/a/")
        other_lang = SeoPath(path="/a/", language="en")
        other_lang.full_clean()
        other_lang.save()
        with_site = SeoPath(path="/a/", site_id=3)
        with_site.full_clean()
        with_site.save()
        assert SeoPath.objects.filter(path="/a/").count() == 3


class TestAllSitesUniquenessDetails:
    def test_form_error_names_the_fields(self, SeoPath):
        from django.core.exceptions import ValidationError

        SeoPath.objects.create(path="/a/")
        with pytest.raises(ValidationError) as excinfo:
            SeoPath(path="/a/").full_clean()
        assert "SEO path rule with this Path, Site and Language already exists." in str(excinfo.value)

    def test_admin_form_reports_an_all_sites_duplicate(self, SeoPath, admin_client):
        """site_scope is not a form field; the constraint on it is still validated."""
        from django.contrib import admin

        SeoPath.objects.create(path="/a/")
        form_class = admin.site._registry[SeoPath].get_form(admin_client.get("/").wsgi_request, None)
        data = {"path": "/a/", "site_id": "", "language": "", "extra_jsonld": "[]"}
        form = form_class(data=data)
        assert not form.is_valid()
        assert "SEO path rule with this Path, Site and Language already exists." in str(form.errors["__all__"])
        form = form_class(data={**data, "site_id": "2"})
        assert form.is_valid(), form.errors

    def test_site_zero_fails_full_clean(self, SeoPath):
        from django.core.exceptions import ValidationError

        with pytest.raises(ValidationError) as excinfo:
            SeoPath(path="/a/", site_id=0).full_clean()
        assert "Site 0 is not a valid site" in str(excinfo.value)

    def test_moving_a_rule_onto_an_all_sites_duplicate_is_refused(self, SeoPath):
        from django.db import IntegrityError, transaction

        SeoPath.objects.create(path="/a/")
        row = SeoPath.objects.create(path="/a/", site_id=2)
        with pytest.raises(IntegrityError), transaction.atomic():
            SeoPath.objects.filter(pk=row.pk).update(site_id=None)

    def test_scope_out_of_step_is_refused(self, SeoPath):
        from django.db import IntegrityError, transaction

        row = SeoPath.objects.create(path="/a/", site_id=2)
        with pytest.raises(IntegrityError), transaction.atomic():
            SeoPath._base_manager.filter(pk=row.pk).update(site_id=3)


@pytest.mark.django_db(transaction=True)
class TestMigrationDuplicateCheck:
    """0002 (0.4.0) refuses all-sites duplicates; 0004 (site_scope constraints) refuses what MySQL let through."""

    APP = "seo_suite_seopath"

    def test_clean_data_passes(self, SeoPath):
        from types import SimpleNamespace

        from django.apps import apps
        from django.db import connection

        module = importlib.import_module("seo_suite.contrib.seopath.migrations.0002_unique_all_sites_rules")
        SeoPath.objects.create(path="/a/")
        SeoPath.objects.create(path="/a/", language="en")
        SeoPath.objects.create(path="/a/", site_id=2)
        assert module.check_duplicate_all_sites_rules(apps, SimpleNamespace(connection=connection)) is None

    def test_0002_duplicates_stop_the_migration_with_a_list(self):
        Old = migrate((self.APP, "0001_initial")).get_model(self.APP, "SeoPath")
        try:
            Old.objects.create(path="/dup/", language="en")
            Old.objects.create(path="/dup/", language="en")
            Old.objects.create(path="/single/")
            with pytest.raises(RuntimeError) as excinfo:
                migrate((self.APP, "0002_unique_all_sites_rules"))
            message = str(excinfo.value)
            assert "path='/dup/' language='en': 2 rows" in message
            assert "/single/" not in message
            assert "run migrate again" in message
            assert Old.objects.filter(path="/dup/").count() == 2  # nothing deleted
        finally:
            Old.objects.all().delete()
            migrate_to_latest()

    def test_0004_duplicates_and_site_zero_stop_the_migration_with_a_list(self, SeoPath):
        Old = migrate((self.APP, "0003_site_scope")).get_model(self.APP, "SeoPath")
        try:
            # MySQL and MariaDB never created the 0.4.0 all-sites constraint.
            drop_partial_unique("seopath_unique_path_lang_all_sites")
            a = Old.objects.create(path="/dup/", language="en")
            b = Old.objects.create(path="/dup/", language="en")
            zero = Old.objects.create(path="/zero/", site_id=0)
            Old.objects.create(path="/single/")
            Old.objects.create(path="/dup/", language="en", site_id=4)
            with pytest.raises(RuntimeError) as excinfo:
                migrate((self.APP, "0004_site_scope_constraints"))
            message = str(excinfo.value)
            assert f"path='/dup/' all sites language='en': 2 rows, id {a.pk}, {b.pk}" in message
            assert f"site_id=0 (not a valid site; set it to blank for all sites): rows with id {zero.pk}" in message
            assert "/single/" not in message and "site_id=4" not in message
            assert "Nothing was changed" in message
            assert Old.objects.count() == 5  # nothing deleted
            # The application keeps working at 0003: the surplus row can be deleted as the message says.
            Old.objects.filter(pk=b.pk).delete()  # the 0003 model: later migrations added columns
            assert Old.objects.get(pk=a.pk).site_scope == 0
        finally:
            Old.objects.all().delete()
            restore_partial_unique(Old, "seopath_unique_path_lang_all_sites")
            migrate_to_latest()

    def test_0003_fills_the_scope(self, SeoPath, monkeypatch):
        module = importlib.import_module("seo_suite.contrib.seopath.migrations.0003_site_scope")
        monkeypatch.setattr(module, "BATCH_SIZE", 2)
        Old = migrate((self.APP, "0002_unique_all_sites_rules")).get_model(self.APP, "SeoPath")
        try:
            for i, site in enumerate([None, 1, 2, None, 3]):
                Old.objects.create(path=f"/p{i}/", site_id=site)
            At0003 = migrate((self.APP, "0003_site_scope")).get_model(self.APP, "SeoPath")
            pairs = list(At0003.objects.order_by("path").values_list("site_id", "site_scope"))
            assert pairs == [(None, 0), (1, 1), (2, 2), (None, 0), (3, 3)]
        finally:
            migrate_to_latest()
            SeoPath._base_manager.all().delete()


class TestScriptPrefix:
    @staticmethod
    def _request(rf):
        return rf.get("/about/", SCRIPT_NAME="/app")

    def test_request_has_the_prefix(self, rf):
        request = self._request(rf)
        assert request.path == "/app/about/"
        assert request.path_info == "/about/"

    def test_app_relative_rule_matches(self, SeoPath, provider, rf):
        SeoPath.objects.create(path="/about/", title="Relative")
        md = provider.provide(Context(request=self._request(rf), language="en"))
        assert md is not None and md.title == "Relative"

    def test_full_path_rule_matches_and_wins(self, SeoPath, provider, rf):
        SeoPath.objects.create(path="/about/", title="Relative")
        SeoPath.objects.create(path="/app/about/", title="Full")
        md = provider.provide(Context(request=self._request(rf), language="en"))
        assert md.title == "Full"

    def test_site_and_language_still_decide_first(self, SeoPath, provider, rf):
        SeoPath.objects.create(path="/app/about/", title="Full, all languages")
        SeoPath.objects.create(path="/about/", title="Relative, English", language="en")
        md = provider.provide(Context(request=self._request(rf), language="en"))
        assert md.title == "Relative, English"

    def test_resolver_uses_the_app_relative_rule(self, SeoPath, rf):
        SeoPath.objects.create(path="/about/", title="Relative")
        result = Resolver().resolve(Context(request=self._request(rf), language="en"))
        assert result.title.startswith("Relative")


def _seopath_queries(captured):
    return [q for q in captured.captured_queries if "seo_suite_seopath_seopath" in q["sql"]]


class TestPathLookupCache:
    def test_cached_miss_runs_one_query(self, SeoPath, django_assert_num_queries, django_capture_on_commit_callbacks):
        from django.db import connection
        from django.test import override_settings
        from django.test.utils import CaptureQueriesContext

        with override_settings(SEO_SUITE={"CACHE_TTL": 300}):
            r = Resolver()
            ctx = {"path": "/no-rule/", "language": "en"}
            with CaptureQueriesContext(connection) as first:
                assert r.resolve(Context(**ctx)).meta_description is None
            assert len(_seopath_queries(first)) == 1
            with django_assert_num_queries(0):
                assert r.resolve(Context(**ctx)).meta_description is None

            with django_capture_on_commit_callbacks(execute=True):
                SeoPath.objects.create(path="/no-rule/", description="Now there is a rule")
            assert r.resolve(Context(**ctx)).meta_description == "Now there is a rule"
            with django_assert_num_queries(0):
                assert r.resolve(Context(**ctx)).meta_description == "Now there is a rule"

    def test_cache_key_separates_site_language_and_paths(self, SeoPath):
        from django.test import override_settings

        SeoPath.objects.create(path="/k/", title="All")
        SeoPath.objects.create(path="/k/", title="Site 4", site_id=4)
        SeoPath.objects.create(path="/k/", title="Thai", language="th")
        with override_settings(SEO_SUITE={"CACHE_TTL": 300}):
            r = Resolver()
            assert r.resolve(Context(path="/k/", language="en")).title.startswith("All")
            assert r.resolve(Context(path="/k/", site_id=4, language="en")).title.startswith("Site 4")
            assert r.resolve(Context(path="/k/", language="th")).title.startswith("Thai")
            assert r.resolve(Context(path="/other/", language="en")).title is None

    def test_without_cache_every_resolution_queries(self, SeoPath, django_assert_num_queries):
        from django.test import override_settings

        with override_settings(SEO_SUITE={"CACHE_TTL": 0}):
            r = Resolver()
            for _ in range(2):
                with django_assert_num_queries(1):
                    assert r.resolve(Context(path="/no-rule/", language="en")).meta_description is None
