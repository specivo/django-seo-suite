"""Path-keyed SEO overrides — admin-editable metadata for arbitrary URLs.

No ContentType is involved: rows are keyed by URL path (+ optional site/language),
which naturally covers both model-backed pages and model-less views.
"""

from __future__ import annotations

from django.db import models
from django.utils.translation import gettext_lazy as _

from seo_suite.site_scope import SiteScopeMixin, site_scope_check

from .abstract import AbstractSeoPath

__all__ = ["AbstractSeoPath", "SeoPath"]


class SeoPath(SiteScopeMixin, AbstractSeoPath):
    class Meta:
        app_label = "seo_suite_seopath"
        verbose_name = _("SEO path rule")
        verbose_name_plural = _("SEO path rules")
        constraints = [
            # site_scope (0 = all sites), not the nullable site_id: NULLs never
            # collide in a unique constraint, and MySQL/MariaDB have no partial
            # indexes, so this one rule covers all-sites rows on every database.
            models.UniqueConstraint(
                fields=["path", "site_scope", "language"],
                name="seopath_unique_path_scope_lang",
            ),
            site_scope_check("seopath_scope_matches_site"),
        ]
        indexes = [models.Index(fields=["path", "site_id"])]
