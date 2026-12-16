from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class RedirectsConfig(AppConfig):
    name = "seo_suite.contrib.redirects"
    label = "seo_suite_redirects"
    verbose_name = _("SEO Suite — Redirects")
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        from django.db.models.signals import post_delete, post_save

        from .changes import on_rule_change
        from .checks import register_checks
        from .models import Redirect

        post_save.connect(on_rule_change, sender=Redirect, dispatch_uid="seo_suite_redirects_save")
        post_delete.connect(on_rule_change, sender=Redirect, dispatch_uid="seo_suite_redirects_delete")
        register_checks()
        _register_purge_target()
        _register_import_purge_target()


def _register_purge_target() -> None:
    """``seo_purge notfound``: the 404 log, by ``NOT_FOUND_LOG_RETENTION_DAYS`` and ``NOT_FOUND_LOG_MAX_ROWS``."""
    from seo_suite.maintenance import PurgeTarget, purge_registry

    from .models import NotFoundPath
    from .notfound import evictable

    purge_registry.register(
        PurgeTarget(
            name="notfound",
            queryset=NotFoundPath,
            age_field="last_seen",
            retention="NOT_FOUND_LOG_RETENTION_DAYS",
            row_cap="NOT_FOUND_LOG_MAX_ROWS",
            description="the 404 log (seo_suite.contrib.redirects)",
            evictable=evictable,
        )
    )


def _register_import_purge_target() -> None:
    """``seo_purge imports``: import state (F09) untouched for a day, and stored uploads left behind."""
    from seo_suite.maintenance import PurgeTarget, purge_registry

    from .imports import RETENTION_DAYS, remove_orphan_files
    from .models import RedirectImport

    purge_registry.register(
        PurgeTarget(
            name="imports",
            queryset=RedirectImport,
            age_field="updated_at",
            retention=RETENTION_DAYS,
            description="state of redirect imports and their stored uploads (seo_suite.contrib.redirects)",
            after_purge=remove_orphan_files,
        )
    )
