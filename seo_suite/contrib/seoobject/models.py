"""Generic-relation SEO overrides — for third-party models you can't edit.

This is the ONLY place ContentTypes are used in the package. It is opt-in (the
app must be installed) and gated further by the ``SEO_SUITE['OBJECT_MODELS']``
allowlist, so no ContentType query happens for ordinary objects.
"""

from __future__ import annotations

from django.db import models
from django.utils.translation import gettext_lazy as _

from .abstract import AbstractSeoObject

__all__ = ["AbstractSeoObject", "SeoObject"]


class SeoObject(AbstractSeoObject):
    class Meta:
        app_label = "seo_suite_seoobject"
        verbose_name = _("SEO object rule")
        verbose_name_plural = _("SEO object rules")
        constraints = [
            models.UniqueConstraint(
                fields=["content_type", "object_id", "site_id", "language"],
                name="seoobject_unique_object_site_lang",
            ),
            # NULLs are distinct in SQL, so the constraint above never fires for
            # all-sites rules. MySQL/MariaDB have no partial indexes (check
            # models.W036): there only full_clean() (the admin form) enforces it.
            models.UniqueConstraint(
                fields=["content_type", "object_id", "language"],
                condition=models.Q(site_id__isnull=True),
                name="seoobject_unique_object_lang_all_sites",
            ),
        ]
        indexes = [models.Index(fields=["content_type", "object_id"])]
