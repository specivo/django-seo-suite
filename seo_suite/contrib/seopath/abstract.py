"""``AbstractSeoPath``: the reusable base of the path-keyed override table.

Kept apart from ``models.py`` so an extension can subclass it without importing
the concrete ``SeoPath`` model (and without installing this contrib app).
"""

from __future__ import annotations

from django.db import models
from django.utils.translation import gettext_lazy as _

from ..base import AbstractSeoColumns


class AbstractSeoPath(AbstractSeoColumns):
    """Reusable base (fields + ``to_metadata``); extend it in your own app."""

    path = models.CharField(max_length=500, db_index=True, help_text=_("URL path, e.g. /about/"))
    site_id = models.PositiveIntegerField(
        null=True,
        blank=True,
        db_index=True,
        help_text=_("Leave blank to apply to all sites."),
    )
    language = models.CharField(max_length=10, blank=True, help_text=_("Leave blank to apply to all languages."))

    class Meta:
        abstract = True

    def __str__(self) -> str:
        return self.path
