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
            )
        ]
        indexes = [models.Index(fields=["path", "site_id"])]
