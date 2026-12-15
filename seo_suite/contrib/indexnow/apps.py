from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class IndexNowAppConfig(AppConfig):
    name = "seo_suite.contrib.indexnow"
    label = "seo_suite_indexnow"
    verbose_name = _("SEO Suite — IndexNow")
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        from .enqueue import connect_receivers

        connect_receivers()
        _register_purge_target()


def _retention_days() -> int:
    from seo_suite.indexnow.config import indexnow_config

    return indexnow_config().max_age_days


def _register_purge_target() -> None:
    """``seo_purge indexnow``: queued rows older than ``INDEXNOW["MAX_AGE_DAYS"]``."""
    from seo_suite.maintenance import PurgeTarget, purge_registry

    from .models import PendingUrl

    purge_registry.register(
        PurgeTarget(
            name="indexnow",
            queryset=PendingUrl,
            age_field="queued_at",
            retention=_retention_days,
            description="the IndexNow queue (seo_suite.contrib.indexnow)",
        )
    )
