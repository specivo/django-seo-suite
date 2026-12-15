from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class SeoObjectConfig(AppConfig):
    name = "seo_suite.contrib.seoobject"
    label = "seo_suite_seoobject"
    verbose_name = _("SEO Suite — Object rules")
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        from seo_suite.cache import connect_object_rule_invalidation
        from seo_suite.providers.registry import provider_registry

        from .models import SeoObject
        from .provider import ObjectProvider

        provider_registry.register(ObjectProvider(), name="seo_suite.contrib.seoobject.ObjectProvider")
        # Editing a rule expires the cached resolution of the object it targets.
        connect_object_rule_invalidation(SeoObject)
