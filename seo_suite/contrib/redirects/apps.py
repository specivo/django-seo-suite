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
