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
    # Set by ``seo_pin --apply`` (adoption): a digest of the values it wrote. Blank for
    # rules a person wrote. A rule whose values no longer match the digest was edited
    # since and is left alone; the admin clears it when a person saves the rule.
    pin_digest = models.CharField(
        _("pinned by seo_pin"),
        max_length=64,
        blank=True,
        default="",
        editable=False,
        help_text=_("Set when seo_pin created the rule from the site's earlier values; cleared when edited here."),
    )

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
