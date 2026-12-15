"""Path-keyed SEO overrides — admin-editable metadata for arbitrary URLs.

No ContentType is involved: rows are keyed by URL path (+ optional site/language),
which naturally covers both model-backed pages and model-less views.
"""

from __future__ import annotations

from django.db import models
from django.utils.translation import gettext_lazy as _

from .abstract import AbstractSeoPath

__all__ = ["AbstractSeoPath", "SeoPath"]


class SeoPath(AbstractSeoPath):
    class Meta:
        app_label = "seo_suite_seopath"
        verbose_name = _("SEO path rule")
        verbose_name_plural = _("SEO path rules")
        constraints = [
            models.UniqueConstraint(
                fields=["path", "site_id", "language"],
                name="seopath_unique_path_site_lang",
            ),
            # NULLs are distinct in SQL, so the constraint above never fires for
            # all-sites rows. MySQL/MariaDB have no partial indexes (check
            # models.W036): there only full_clean() (the admin form) enforces it.
            models.UniqueConstraint(
                fields=["path", "language"],
                condition=models.Q(site_id__isnull=True),
                name="seopath_unique_path_lang_all_sites",
            ),
        ]
        indexes = [models.Index(fields=["path", "site_id"])]
