"""Admin support for rules ``seo_pin`` created: a "Pinned by seo_pin" filter, and ownership on edit.

A rule ``seo_pin --apply`` wrote carries ``pin_digest``. When a person saves it in the
admin with changed values, the digest is cleared: the rule is theirs from then on,
``seo_pin`` never updates it and ``seo_pin --remove`` never deletes it.
"""

from __future__ import annotations

from django.contrib import admin
from django.utils.translation import gettext_lazy as _

__all__ = ["PinnedAdminMixin", "PinnedListFilter"]


class PinnedListFilter(admin.SimpleListFilter):
    title = _("pinned by seo_pin")
    parameter_name = "pinned"

    def lookups(self, request, model_admin):
        return (("yes", _("Yes")), ("no", _("No")))

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.exclude(pin_digest="")
        if self.value() == "no":
            return queryset.filter(pin_digest="")
        return queryset


class PinnedAdminMixin:
    """Clear ``pin_digest`` when a person changes a pinned rule's values."""

    def save_model(self, request, obj, form, change):
        if change and form.has_changed() and obj.pin_digest:
            obj.pin_digest = ""
        super().save_model(request, obj, form, change)
