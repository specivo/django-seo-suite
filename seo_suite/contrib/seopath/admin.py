from django.contrib import admin
from django.utils.translation import gettext_lazy as _

from seo_suite.admin_guard import IndexingGuardNoticeMixin
from seo_suite.forms import RobotsDirectivesField

from ..jsonld_admin import JsonLdAdminMixin
from ..pinning import PinnedAdminMixin, PinnedListFilter
from .models import SeoPath


@admin.register(SeoPath)
class SeoPathAdmin(JsonLdAdminMixin, PinnedAdminMixin, IndexingGuardNoticeMixin, admin.ModelAdmin):
    list_display = ("path", "site_id", "language", "title", "robots")
    list_filter = ("site_id", "language", "robots", PinnedListFilter)
    search_fields = ("path", "title", "description")
    fieldsets = (
        (None, {"fields": ("path", "site_id", "language")}),
        (_("Metadata"), {"fields": ("title", "description", "keywords", "robots", "canonical", "og_image")}),
        (_("Structured data"), {"fields": ("extra_jsonld",), "classes": ("collapse",)}),
    )

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        # The robots column is edited with one control per directive.
        if db_field.name == "robots":
            return RobotsDirectivesField.for_db_field(db_field, **kwargs)
        return super().formfield_for_dbfield(db_field, request, **kwargs)
