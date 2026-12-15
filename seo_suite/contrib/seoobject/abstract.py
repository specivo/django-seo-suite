"""``AbstractSeoObject``: the reusable base of the generic-relation override table.

Kept apart from ``models.py`` so an extension can subclass it without importing
the concrete ``SeoObject`` model (and without installing this contrib app). It
does need ``django.contrib.contenttypes`` installed.
"""

from __future__ import annotations

from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.db import models

from ..base import AbstractSeoColumns


class AbstractSeoObject(AbstractSeoColumns):
    """Reusable base; extend it in your own app to add columns/behavior."""

    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveIntegerField(db_index=True)
    content_object = GenericForeignKey("content_type", "object_id")

    site_id = models.PositiveIntegerField(null=True, blank=True, db_index=True)
    language = models.CharField(max_length=10, blank=True)

    class Meta:
        abstract = True

    def __str__(self) -> str:
        return f"SEO for {self.content_type}#{self.object_id}"
