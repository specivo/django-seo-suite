"""App config: wires extension autodiscovery and cache invalidation at startup."""

from __future__ import annotations

from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class SeoSuiteConfig(AppConfig):
    name = "seo_suite"
    label = "seo_suite"
    verbose_name = _("SEO Suite")
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        # Imported lazily so importing the package never requires Django setup.
        from .cache import connect_invalidation, connect_robots_invalidation
        from .checks import register_checks
        from .extension import autodiscover_extensions

        connect_invalidation()
        connect_robots_invalidation()
        autodiscover_extensions()
        register_checks()
        self._install_admin_grouping()

        # --- sitemaps: expire cached sitemap pages when their rows change ---
        from .sitemaps.cache import connect_sitemap_invalidation

        connect_sitemap_invalidation()

        # --- admin preferences: built-in definitions, invalidation, checks ---
        from .preferences import builtin
        from .preferences import checks as preference_checks
        from .preferences import store as preference_store

        builtin.register_builtin()
        preference_store.connect()
        preference_checks.register_checks()

    @staticmethod
    def _install_admin_grouping() -> None:
        """Render the suite's apps as one 'SEO Suite' admin section (opt-out)."""
        from django.apps import apps as django_apps

        if not django_apps.is_installed("django.contrib.admin"):
            return
        from .conf import get_settings

        if not get_settings()["ADMIN_GROUP_APPS"]:
            return
        from django.contrib import admin

        from .admin_grouping import install_app_grouping

        install_app_grouping(admin.site)
