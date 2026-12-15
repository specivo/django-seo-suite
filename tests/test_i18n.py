"""User-facing strings are marked for translation (lazy where evaluated at import time)."""

from django.apps import apps
from django.utils.functional import Promise

from seo_suite.admin_grouping import SECTION_NAME
from seo_suite.models import RobotsTxt


def test_core_model_strings_are_lazy():
    meta = RobotsTxt._meta
    assert isinstance(meta.verbose_name, Promise)
    assert isinstance(meta.verbose_name_plural, Promise)
    assert isinstance(meta.get_field("content").help_text, Promise)
    # English output is unchanged.
    assert str(meta.verbose_name) == "robots.txt version"


def test_app_and_admin_section_names_are_lazy():
    assert isinstance(apps.get_app_config("seo_suite").verbose_name, Promise)
    assert isinstance(SECTION_NAME, Promise)
    assert str(SECTION_NAME) == "SEO Suite"


def test_robots_str_goes_through_gettext(monkeypatch):
    from seo_suite import models as seo_models

    row = RobotsTxt(version=2, site_id=None, is_active=True)
    assert str(row) == "robots.txt v2 (all sites, active)"
    assert str(RobotsTxt(version=3, site_id=7, is_active=False)) == "robots.txt v3 (site 7, inactive)"

    catalog = {
        "robots.txt v%(version)s (%(scope)s, %(state)s)": "%(state)s: robots.txt %(version)s / %(scope)s",
        "all sites": "ALL",
        "active": "LIVE",
    }
    monkeypatch.setattr(seo_models, "gettext", lambda message: catalog.get(message, message))
    # Named placeholders let a translation reorder the parts.
    assert str(row) == "LIVE: robots.txt 2 / ALL"
