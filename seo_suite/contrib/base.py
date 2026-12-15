"""Shared abstract columns for the DB-backed providers (seopath, seoobject)."""

from __future__ import annotations

from django.db import models
from django.utils.translation import gettext_lazy as _

from ..metadata import SeoMetadata


def rule_specificity(row, site_id, lang) -> int:
    """How specific an override row is for the current site and language.

    2 points for an exact site match, 1 for an exact language match; an
    all-sites / all-languages row scores 0. The providers pick the row with the
    highest score among the candidates their query returned.
    """
    score = 0
    if row.site_id is not None and row.site_id == site_id:
        score += 2
    if row.language and row.language == lang:
        score += 1
    return score


class AbstractSeoColumns(models.Model):
    """The editable metadata columns + ``to_metadata`` conversion."""

    title = models.CharField(max_length=255, blank=True)
    description = models.TextField(blank=True)
    keywords = models.CharField(max_length=255, blank=True)
    robots = models.CharField(max_length=100, blank=True)
    canonical = models.CharField(max_length=500, blank=True)
    og_image = models.CharField(max_length=500, blank=True)
    extra_jsonld = models.JSONField(default=list, blank=True, help_text=_("List of JSON-LD objects."))

    class Meta:
        abstract = True

    def to_metadata(self) -> SeoMetadata:
        kwargs = {}
        if self.title:
            kwargs["title"] = self.title
        if self.description:
            kwargs["meta_description"] = self.description
        if self.keywords:
            kwargs["meta_keywords"] = self.keywords
        if self.robots:
            kwargs["robots"] = self.robots
        if self.canonical:
            kwargs["canonical_url"] = self.canonical
        if self.og_image:
            kwargs["og_image"] = self.og_image
        if self.extra_jsonld:
            kwargs["jsonld"] = list(self.extra_jsonld)
        return SeoMetadata.partial(**kwargs)
