"""ObjectProvider: generic-relation SEO for allowlisted (third-party) models."""

from __future__ import annotations

from django.db.models import Q

from ...cache import is_allowlisted
from ...providers import PRECEDENCE_OBJECT, Context, Provider
from ...providers.prefetch import chunk_size, chunked
from ..base import rule_specificity


def _target_pk(obj):
    """The integer primary key of an allowlisted model instance, else ``None``."""
    if obj is None:
        return None
    meta = getattr(obj, "_meta", None)
    pk = getattr(obj, "pk", None)
    if meta is None or pk is None:
        return None
    # ``object_id`` is a PositiveIntegerField: a UUID or string key can never
    # match a row, and filtering with it would raise on every request.
    if not isinstance(pk, int) or isinstance(pk, bool):
        return None
    if not is_allowlisted(f"{meta.app_label}.{meta.model_name}"):
        return None  # no ContentType query for non-allowlisted models
    return pk


def _filtered(qs, site_id, lang):
    qs = qs.filter(Q(site_id=site_id) | Q(site_id__isnull=True))
    return qs.filter(Q(language=lang) | Q(language=""))


class ObjectProvider(Provider):
    priority = PRECEDENCE_OBJECT

    def provide(self, context: Context):
        obj = context.object
        pk = _target_pk(obj)
        if pk is None:
            return None

        from django.contrib.contenttypes.models import ContentType

        from .models import SeoObject

        ct = ContentType.objects.get_for_model(obj)
        lang = context.language or ""
        group = context.prefetched(self, {}).get((context.site_id, lang, ct.pk))
        candidates = None if group is None else group.get(pk)
        if candidates is None:
            candidates = list(_filtered(SeoObject.objects.filter(content_type=ct, object_id=pk), context.site_id, lang))
        if not candidates:
            return None
        best = max(candidates, key=lambda row: rule_specificity(row, context.site_id, lang))
        return best.to_metadata()

    # -- batched lookups (sitemaps) ----------------------------------------------
    def prefetch(self, contexts: list[Context]) -> dict:
        """``{(site_id, language, content_type_id): {object_id: [rows]}}`` for a sitemap page."""
        from django.contrib.contenttypes.models import ContentType

        groups: dict[tuple, set[int]] = {}
        for context in contexts:
            pk = _target_pk(context.object)
            if pk is None or context.request is not None:
                continue
            ct_id = ContentType.objects.get_for_model(context.object).pk
            groups.setdefault((context.site_id, context.language or "", ct_id), set()).add(pk)
        return {key: self._rows_for(sorted(pks), key[2], key[0], key[1]) for key, pks in groups.items()}

    @staticmethod
    def _rows_for(pks: list[int], ct_id, site_id, lang) -> dict[int, list]:
        from .models import SeoObject

        found: dict[int, list] = {pk: [] for pk in pks}
        for chunk in chunked(pks, chunk_size(SeoObject)):
            queryset = SeoObject.objects.filter(content_type_id=ct_id, object_id__in=chunk)
            for row in _filtered(queryset, site_id, lang):
                found.setdefault(row.object_id, []).append(row)
        return found
