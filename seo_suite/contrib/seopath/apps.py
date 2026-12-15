from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class SeoPathConfig(AppConfig):
    name = "seo_suite.contrib.seopath"
    label = "seo_suite_seopath"
    verbose_name = _("SEO Suite — Path rules")
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        from seo_suite.cache import connect_path_rule_invalidation
        from seo_suite.providers.registry import provider_registry

        from .models import SeoPath
        from .provider import PathProvider

        provider_registry.register(PathProvider(), name="seo_suite.contrib.seopath.PathProvider")
        # A path cannot be mapped to objects: editing a rule expires every cached resolution.
        connect_path_rule_invalidation(SeoPath)
