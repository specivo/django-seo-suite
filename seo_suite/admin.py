"""Admin for the versioned robots.txt workflow.

Save-to-publish: adding a version publishes it immediately and snapshots the
previously-active version as history. Existing versions are immutable (their
served content can't be edited in place), so the live robots.txt only ever
changes by adding a new version. Use the "Roll back" action to re-publish an
older version; it needs the change permission.
"""

from __future__ import annotations

from django.contrib import admin, messages
from django.db import IntegrityError, router, transaction
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from .admin_guard import IndexingGuardNoticeMixin
from .admin_presets import AiCrawlerPresetsMixin
from .models import RobotsTxt, without_hidden_sitemaps

RACE_MESSAGE = _("Another version was published at the same time. Reload and try again.")


@admin.register(RobotsTxt)
class RobotsTxtAdmin(AiCrawlerPresetsMixin, IndexingGuardNoticeMixin, admin.ModelAdmin):
    list_display = ("version", "label", "site_id", "is_active", "created_at", "activated_at", "created_by")
    list_filter = ("is_active", "site_id")
    search_fields = ("label", "note", "content")
    date_hierarchy = "created_at"
    ordering = ("-created_at",)
    actions = ["activate_selected"]

    _status_fields = ("is_active", "version", "created_at", "activated_at", "created_by")

    def get_fieldsets(self, request, obj=None):
        if obj is None:
            description = _(
                "Saving publishes this immediately as the live robots.txt; "
                "the current version is kept as history."
            )
        else:
            description = _(
                "Past versions are read-only. To change robots.txt, add a new "
                "version. Use the Activate action to roll back."
            )
        main = (None, {"fields": ("label", "site_id", "content", "note"), "description": description})
        status = (_("Status"), {"fields": self._status_fields})
        # AI crawler presets: add form only (past versions are read-only).
        presets = self.preset_fieldsets() if obj is None else ()
        return (main, *presets, status)

    def get_readonly_fields(self, request, obj=None):
        readonly = list(self._status_fields)
        if obj is not None:
            # Existing versions are immutable snapshots: lock the served body and scope.
            readonly += ["content", "site_id"]
        return readonly

    def get_changeform_initial_data(self, request):
        # Start a new version from the current live (global) content, so editing
        # and saving feels like "edit the current robots.txt".
        # Lines naming a hidden sitemap are not served, and the add form refuses them.
        active = RobotsTxt.get_active(None)
        return {"content": without_hidden_sitemaps(active.content)} if active else {}

    def change_view(self, request, object_id, form_url="", extra_context=None):
        obj = self.get_object(request, object_id)
        if obj is not None and request.method == "GET" and without_hidden_sitemaps(obj.content) != obj.content:
            self.message_user(
                request,
                gettext(
                    "This version has lines that name a hidden sitemap (SITEMAP_HIDDEN). They are left out "
                    "when robots.txt is served."
                ),
                level=messages.WARNING,
            )
        return super().change_view(request, object_id, form_url, extra_context)

    def save_model(self, request, obj, form, change):
        username = request.user.get_username()
        if change:
            super().save_model(request, obj, form, change)
            return
        obj.created_by = username
        with transaction.atomic(using=router.db_for_write(RobotsTxt, instance=obj)):
            super().save_model(request, obj, form, change)
            # Publish now and keep the previous active version as history.
            published = self._activate(request, obj, username)
        if published:
            self.message_user(
                request,
                gettext("Published robots.txt v%(version)s for %(scope)s.")
                % {"version": obj.version, "scope": self._scope(obj)},
                level=messages.SUCCESS,
            )
            self.preset_messages(request, form)

    @admin.action(description=_("Roll back to the selected version (re-publish it)"), permissions=["change"])
    def activate_selected(self, request, queryset):
        if queryset.count() != 1:
            self.message_user(request, gettext("Select exactly one version to activate."), level=messages.ERROR)
            return
        obj = queryset.first()
        if not self._activate(request, obj, request.user.get_username()):
            return
        self.message_user(
            request,
            gettext("Rolled back: robots.txt v%(version)s is now live for %(scope)s.")
            % {"version": obj.version, "scope": self._scope(obj)},
            level=messages.SUCCESS,
        )

    def _activate(self, request, obj, username) -> bool:
        """Run ``obj.activate()``; on a lost publishing race show an error instead of a 500.

        ``activate()`` runs in its own savepoint, so a lost race rolls back only the
        activation: a newly added version stays saved, inactive, as history.
        """
        try:
            obj.activate(username)
        except IntegrityError:
            obj.refresh_from_db(fields=["is_active", "active_marker", "activated_at", "created_by"])
            self.message_user(request, RACE_MESSAGE, level=messages.ERROR)
            return False
        return True

    def get_urls(self):
        """Adds the read-only "Explain a sitemap URL" page (``admin:seo_suite_sitemap_explain``)."""
        from django.urls import path

        from .sitemaps.admin_explain import sitemap_explain_view

        def explain_view(request):
            return sitemap_explain_view(self, request)

        explain = path("sitemap-explain/", self.admin_site.admin_view(explain_view), name="seo_suite_sitemap_explain")
        return [explain, *super().get_urls()]

    @staticmethod
    def _scope(obj) -> str:
        if obj.site_id is not None:
            return gettext("site %(id)s") % {"id": obj.site_id}
        return gettext("all sites")


# The "SEO Suite preferences" page (registers PreferenceAdmin).
from .preferences import admin as _preferences_admin  # noqa: E402, F401
