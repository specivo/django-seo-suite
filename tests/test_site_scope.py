"""The non-null ``site_scope`` column (seo_suite.site_scope), on RobotsTxt.

The contrib models use the same mixin; their own tests cover their constraints.
"""

import importlib

import pytest
from django.db import IntegrityError, transaction

from seo_suite.models import RobotsTxt
from seo_suite.site_scope import ALL_SITES_SCOPE, site_scope
from tests.db_features import drop_partial_unique, migrate, migrate_to_latest, restore_partial_unique

pytestmark = pytest.mark.django_db

SCOPE_MIGRATION = ("seo_suite", "0003_robots_site_scope")
CONSTRAINT_MIGRATION = ("seo_suite", "0004_robots_site_scope_constraints")


def _scope_of(pk):
    return RobotsTxt.objects.values_list("site_scope", flat=True).get(pk=pk)


class TestHelper:
    def test_all_sites_is_zero(self):
        assert ALL_SITES_SCOPE == 0
        assert site_scope(None) == 0

    def test_a_site_is_its_id(self):
        assert site_scope(7) == 7


class TestKeptInStep:
    def test_save_fills_it(self):
        assert RobotsTxt.objects.create(content="a").site_scope == 0
        row = RobotsTxt.objects.create(content="b", site_id=5)
        assert row.site_scope == 5 and _scope_of(row.pk) == 5

    def test_save_with_update_fields_site_id(self):
        row = RobotsTxt.objects.create(content="a", site_id=5)
        row.site_id = 6
        row.save(update_fields=["site_id"])
        assert _scope_of(row.pk) == 6
        row.site_id = None
        row.save(update_fields=["site_id"])
        assert _scope_of(row.pk) == 0

    def test_bulk_create_fills_it(self):
        rows = RobotsTxt.objects.bulk_create(
            [RobotsTxt(content="a", site_id=3, version=1), RobotsTxt(content="b", version=1)], batch_size=500
        )
        assert [row.site_scope for row in rows] == [3, 0]
        assert set(RobotsTxt.objects.values_list("site_id", "site_scope")) == {(3, 3), (None, 0)}

    def test_queryset_update_of_site_id(self):
        row = RobotsTxt.objects.create(content="a", site_id=5)
        RobotsTxt.objects.filter(pk=row.pk).update(site_id=8)
        assert _scope_of(row.pk) == 8
        RobotsTxt.objects.filter(pk=row.pk).update(site_id=None)
        assert _scope_of(row.pk) == 0

    def test_queryset_update_with_an_expression(self):
        from django.db.models import F

        row = RobotsTxt.objects.create(content="a", site_id=5)
        RobotsTxt.objects.filter(pk=row.pk).update(site_id=F("site_id") + 1)
        assert _scope_of(row.pk) == 6

    def test_bulk_update_of_site_id(self):
        row = RobotsTxt.objects.create(content="a", site_id=5)
        row.site_id = 9
        RobotsTxt.objects.bulk_update([row], ["site_id"], batch_size=500)
        assert _scope_of(row.pk) == 9 and row.site_scope == 9


class TestDatabaseRefusesAScopeOutOfStep:
    """Writes that bypass the manager (here the plain base manager) are refused by the check constraint."""

    def test_site_id_changed_alone(self):
        row = RobotsTxt.objects.create(content="a", site_id=5)
        with pytest.raises(IntegrityError), transaction.atomic():
            RobotsTxt._base_manager.filter(pk=row.pk).update(site_id=6)

    def test_site_id_cleared_alone(self):
        # NULL site_id with a site's scope: a CHECK passes on UNKNOWN unless the condition rules it out.
        row = RobotsTxt.objects.create(content="a", site_id=5)
        with pytest.raises(IntegrityError), transaction.atomic():
            RobotsTxt._base_manager.filter(pk=row.pk).update(site_id=None)

    def test_site_zero(self):
        with pytest.raises(IntegrityError), transaction.atomic():
            RobotsTxt.objects.create(content="a", site_id=0)

    def test_site_zero_fails_full_clean(self):
        from django.core.exceptions import ValidationError

        with pytest.raises(ValidationError) as excinfo:
            RobotsTxt(content="a", site_id=0).full_clean()
        assert "Site 0 is not a valid site" in str(excinfo.value)


class TestAllSitesVersionsOnEveryDatabase:
    def test_two_all_sites_rows_cannot_share_a_number(self):
        RobotsTxt.objects.create(content="a")
        with pytest.raises(IntegrityError), transaction.atomic():
            RobotsTxt(content="b", version=1).save(_keep_version=True)

    def test_all_sites_and_a_site_can_share_a_number(self):
        RobotsTxt.objects.create(content="a")
        RobotsTxt(content="b", site_id=1, version=1).save(_keep_version=True)
        assert RobotsTxt.objects.filter(version=1).count() == 2


@pytest.mark.django_db(transaction=True)
class TestScopeMigration:
    """0003 adds and fills the column; 0004 checks the data, then swaps the constraints."""

    def _at_0002(self):
        state = migrate(("seo_suite", "0002_unique_robots_versions"))
        return state.get_model("seo_suite", "RobotsTxt")

    def test_fills_the_column_in_batches(self, monkeypatch):
        module = importlib.import_module("seo_suite.migrations.0003_robots_site_scope")
        monkeypatch.setattr(module, "BATCH_SIZE", 2)
        try:
            Old = self._at_0002()
            for i, site in enumerate([None, 1, 2, None, 3]):
                Old.objects.create(content=str(i), site_id=site, version=i + 1)
            migrate(SCOPE_MIGRATION)
            pairs = list(RobotsTxt.objects.order_by("version").values_list("site_id", "site_scope"))
            assert pairs == [(None, 0), (1, 1), (2, 2), (None, 0), (3, 3)]
        finally:
            RobotsTxt._base_manager.all().delete()
            migrate_to_latest()

    def test_duplicates_and_site_zero_stop_it_with_a_list(self):
        Old = migrate(SCOPE_MIGRATION).get_model("seo_suite", "RobotsTxt")
        try:
            # MySQL and MariaDB never created the 0.4.0 all-sites constraint.
            drop_partial_unique("seo_suite_robots_unique_global_version")
            dup_a = Old.objects.create(content="a", version=1)
            dup_b = Old.objects.create(content="b", version=1)
            zero = Old.objects.create(content="z", site_id=0, version=1)
            Old.objects.create(content="single", version=2)

            with pytest.raises(RuntimeError) as excinfo:
                migrate(CONSTRAINT_MIGRATION)

            message = str(excinfo.value)
            assert f"all sites version=1: rows with id {dup_a.pk}, {dup_b.pk}" in message
            assert f"site_id=0 (not a valid site; set it to blank for all sites): rows with id {zero.pk}" in message
            assert "version=2" not in message
            assert "Nothing was changed" in message
            assert Old.objects.count() == 4  # nothing deleted or renumbered
            # The application keeps working at 0003: the rows can be fixed as the message says.
            assert RobotsTxt.objects.filter(pk=zero.pk).update(site_id=None) == 1
            assert RobotsTxt.objects.get(pk=dup_b.pk).site_scope == 0  # full rows load
        finally:
            Old.objects.all().delete()
            restore_partial_unique(Old, "seo_suite_robots_unique_global_version")
            migrate_to_latest()
        # Clean data: the migration goes through and the new constraint holds.
        RobotsTxt.objects.create(content="a")
        with pytest.raises(IntegrityError):
            RobotsTxt(content="b", version=1).save(_keep_version=True)


class TestUpsert:
    def test_unique_fields_site_id_targets_the_scope(self):
        from django.db import connection

        if not connection.features.supports_update_conflicts_with_target:
            pytest.skip("the database has no conflict target for upserts (MySQL, MariaDB)")
        RobotsTxt(content="old", site_id=3, version=1).save(_keep_version=True)
        RobotsTxt.objects.bulk_create(
            [RobotsTxt(content="new", site_id=3, version=1)],
            update_conflicts=True,
            unique_fields=["site_id", "version"],
            update_fields=["content"],
            batch_size=500,
        )
        assert list(RobotsTxt.objects.values_list("content", "site_scope")) == [("new", 3)]


class TestAdminForm:
    """site_scope is not a form field; constraints that name it are still validated."""

    def _form(self, admin_client, data):
        from django.contrib import admin

        model_admin = admin.site._registry[RobotsTxt]
        request = admin_client.get("/").wsgi_request
        form_class = model_admin.get_form(request, None)
        return form_class(data=data)

    def test_site_zero_is_a_form_error(self, admin_client):
        form = self._form(admin_client, {"label": "", "site_id": "0", "content": "x", "note": ""})
        assert not form.is_valid()
        assert "Site 0 is not a valid site" in str(form.errors)

    def test_a_valid_site_passes(self, admin_client):
        form = self._form(admin_client, {"label": "", "site_id": "4", "content": "x", "note": ""})
        assert form.is_valid(), form.errors
