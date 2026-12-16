from django.contrib import admin

from seo_suite.admin_guard import IndexingGuardNoticeMixin
from seo_suite.forms import RobotsDirectivesField

from ..jsonld_admin import JsonLdAdminMixin
from ..pinning import PinnedAdminMixin, PinnedListFilter
from .models import SeoObject


@admin.register(SeoObject)
class SeoObjectAdmin(JsonLdAdminMixin, PinnedAdminMixin, IndexingGuardNoticeMixin, admin.ModelAdmin):
    list_display = ("content_type", "object_id", "site_id", "language", "title", "robots")
    list_filter = ("content_type", "site_id", "language", PinnedListFilter)
    search_fields = ("title", "description", "object_id")
    raw_id_fields = ("content_type",)

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        # The robots column is edited with one control per directive.
        if db_field.name == "robots":
            return RobotsDirectivesField.for_db_field(db_field, **kwargs)
        return super().formfield_for_dbfield(db_field, request, **kwargs)
