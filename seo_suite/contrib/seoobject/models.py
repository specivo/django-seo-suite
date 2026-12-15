"""Generic-relation SEO overrides — for third-party models you can't edit.

This is the ONLY place ContentTypes are used in the package. It is opt-in (the
app must be installed) and gated further by the ``SEO_SUITE['OBJECT_MODELS']``
allowlist, so no ContentType query happens for ordinary objects.
"""

from __future__ import annotations

from django.db import models
from django.utils.translation import gettext_lazy as _

from seo_suite.site_scope import SiteScopeMixin, site_scope_check

from .abstract import AbstractSeoObject

__all__ = ["AbstractSeoObject", "SeoObject"]


class SeoObject(SiteScopeMixin, AbstractSeoObject):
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
        app_label = "seo_suite_seoobject"
        verbose_name = _("SEO object rule")
        verbose_name_plural = _("SEO object rules")
        constraints = [
            # site_scope (0 = all sites), not the nullable site_id: NULLs never
            # collide in a unique constraint, and MySQL/MariaDB have no partial
            # indexes, so this one rule covers all-sites rows on every database.
            models.UniqueConstraint(
                fields=["content_type", "object_id", "site_scope", "language"],
                name="seoobject_unique_object_scope_lang",
            ),
            site_scope_check("seoobject_scope_matches_site"),
        ]
        indexes = [models.Index(fields=["content_type", "object_id"])]
