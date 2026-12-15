"""ObjectProvider: generic-relation SEO for allowlisted (third-party) models."""

from __future__ import annotations

from django.db.models import Q

from ...cache import is_allowlisted
from ...providers import PRECEDENCE_OBJECT, Context, Provider
from ..base import rule_specificity


class ObjectProvider(Provider):
    priority = PRECEDENCE_OBJECT

    def provide(self, context: Context):
        obj = context.object
        if obj is None:
            return None
        meta = getattr(obj, "_meta", None)
        pk = getattr(obj, "pk", None)
        if meta is None or pk is None:
            return None

        label = f"{meta.app_label}.{meta.model_name}"
        if not is_allowlisted(label):
            return None  # no ContentType query for non-allowlisted models

        # ``object_id`` is a PositiveIntegerField: a UUID or string key can never
        # match a row, and filtering with it would raise on every request.
        if not isinstance(pk, int) or isinstance(pk, bool):
            return None

        from django.contrib.contenttypes.models import ContentType

        from .models import SeoObject

        ct = ContentType.objects.get_for_model(obj)
        lang = context.language or ""
        qs = SeoObject.objects.filter(content_type=ct, object_id=pk)
        qs = qs.filter(Q(site_id=context.site_id) | Q(site_id__isnull=True))
        qs = qs.filter(Q(language=lang) | Q(language=""))
        candidates = list(qs)
        if not candidates:
            return None
        best = max(candidates, key=lambda row: rule_specificity(row, context.site_id, lang))
        return best.to_metadata()
