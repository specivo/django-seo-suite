from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class RedirectsConfig(AppConfig):
    name = "seo_suite.contrib.redirects"
    label = "seo_suite_redirects"
    verbose_name = _("SEO Suite — Redirects")
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        from django.db.models.signals import post_delete, post_save

        from .checks import register_checks
        from .models import Redirect

        post_save.connect(_on_rule_change, sender=Redirect, dispatch_uid="seo_suite_redirects_save")
        post_delete.connect(_on_rule_change, sender=Redirect, dispatch_uid="seo_suite_redirects_delete")
        register_checks()


def _on_rule_change(sender, instance, **kwargs):
    from seo_suite.cache import invalidate_redirects

    invalidate_redirects(using=kwargs.get("using"))
