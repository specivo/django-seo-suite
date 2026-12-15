from django.contrib import admin
from django.utils.translation import gettext_lazy as _

from .models import SeoPath


@admin.register(SeoPath)
class SeoPathAdmin(admin.ModelAdmin):
    list_display = ("path", "site_id", "language", "title", "robots")
    list_filter = ("site_id", "language", "robots")
    search_fields = ("path", "title", "description")
    fieldsets = (
        (None, {"fields": ("path", "site_id", "language")}),
        (_("Metadata"), {"fields": ("title", "description", "keywords", "robots", "canonical", "og_image")}),
        (_("Structured data"), {"fields": ("extra_jsonld",), "classes": ("collapse",)}),
    )
