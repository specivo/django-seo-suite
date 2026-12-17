"""Bounded purge actions for the admin of a table that grows, for hosts with no shell.

Each click deletes for at most ``SEO_SUITE["PURGE_ADMIN_MAX_SECONDS"]`` (5 s by
default), in the same committed batches as ``seo_purge``, then says whether
rows are left. The admin user clicks again until none are::

    from seo_suite.admin_actions import PurgeActionsMixin

    @admin.register(NotFoundPath)
    class NotFoundPathAdmin(PurgeActionsMixin, admin.ModelAdmin):
        purge_target = "notfound"          # a name in maintenance.purge_registry

Two actions, both needing the delete permission:

- ``purge_old_entries``: the target's own retention purge (rows older than
  its retention setting). Which rows are ticked does not matter.
- ``purge_selected_in_batches``: the ticked rows, or with "select all" every
  row the changelist shows (its filters and search included), in batches.
"""

from __future__ import annotations

import logging

import django
from django.contrib import admin, messages
from django.contrib.admin.options import IS_POPUP_VAR
from django.db.transaction import TransactionManagementError
from django.utils.formats import number_format
from django.utils.translation import gettext, ngettext
from django.utils.translation import gettext_lazy as _

from .conf import get_settings
from .maintenance import PurgeResult, _check_queryset, delete_in_batches, purge_registry

logger = logging.getLogger("seo_suite")

if django.VERSION >= (6, 1):
    from django.contrib.admin import ActionLocation

    CHANGE_LIST = ActionLocation.CHANGE_LIST
else:  # Django 5.2 and 6.0 have actions on the changelist only
    CHANGE_LIST = None

# A count of the rows left stops here, so the message never counts a whole big table.
REMAINING_COUNT_CAP = 10_000

# A selection that needs a join (a search or filter across a relation) is
# deleted by its keys, at most this many per click.
SELECTION_KEYS_CAP = 1_000


def super_get_actions(parent, request, action_location):
    """``parent.get_actions()``, passing ``action_location`` (Django 6.1+) only when it was given."""
    if action_location is None:
        return parent.get_actions(request)
    return parent.get_actions(request, action_location=action_location)


class PurgeActionsMixin:
    """Adds the two bounded purge actions to a ``ModelAdmin``; set ``purge_target``."""

    purge_target: str = ""

    def get_actions(self, request, action_location=None):
        # action_location: Django 6.1 (actions on the change form); older versions call get_actions(request).
        actions = super_get_actions(super(), request, action_location)
        if action_location not in (None, CHANGE_LIST):
            return actions
        if self.actions is None or IS_POPUP_VAR in request.GET or not self.has_delete_permission(request):
            return actions
        for name in ("purge_old_entries", "purge_selected_in_batches"):
            if name not in actions:
                actions[name] = self.get_action(name)
        return actions

    @admin.action(description=_("Purge entries past the retention period (one batch run)"), permissions=["delete"])
    def purge_old_entries(self, request, queryset):
        target = self._purge_target(request)
        if target is None:
            return
        try:
            days = target.retention_days() if target.age_field else None
            old = target.older_than(days) if days else None
        except Exception:  # noqa: BLE001 - a broken setting must not turn the page into a 500
            logger.exception("Admin purge: purge target %s is misconfigured", target.name)
            self.message_user(request, gettext("This purge target is misconfigured; see the log."), messages.ERROR)
            return
        if old is None:
            self.message_user(
                request,
                gettext(
                    "Retention is off for %(target)s, so no entry is old enough to purge. Select entries and use "
                    "“Delete selected entries in batches”, or set its retention period."
                )
                % {"target": target.name},
                level=messages.WARNING,
            )
            return
        self._run_purge(request, old, target.batch_size)

    @admin.action(description=_("Delete selected entries in batches"), permissions=["delete"])
    def purge_selected_in_batches(self, request, queryset):
        target = self._purge_target(request, required=False)
        selection = self._deletable_selection(request, queryset.select_related(None).order_by())
        if selection is not None:
            self._run_purge(request, selection, target.batch_size if target else None)

    # ------------------------------------------------------------------ helpers

    def _deletable_selection(self, request, queryset):
        """The selection as a queryset one plain ``DELETE`` can take.

        A changelist search or filter across a relation adds a join or
        ``distinct()``. Such a selection is turned into a list of keys, up to
        :data:`SELECTION_KEYS_CAP` rows.
        """
        try:
            _check_queryset(queryset)
            return queryset
        except TypeError:
            pass
        keys = list(queryset.values_list("pk", flat=True)[: SELECTION_KEYS_CAP + 1])
        if len(keys) > SELECTION_KEYS_CAP:
            self.message_user(
                request,
                gettext(
                    "This search or filter selects more than %(count)s entries across related tables. "
                    "Narrow it, or purge with the seo_purge command."
                )
                % {"count": number_format(SELECTION_KEYS_CAP, force_grouping=True)},
                messages.ERROR,
            )
            return None
        return queryset.model._base_manager.filter(pk__in=keys)

    def _purge_target(self, request, *, required: bool = True):
        try:
            return purge_registry.get(self.purge_target)
        except KeyError:
            if required:
                self.message_user(
                    request,
                    gettext("No purge target is registered as “%(name)s”.") % {"name": self.purge_target},
                    level=messages.ERROR,
                )
            return None

    def _run_purge(self, request, queryset, batch_size) -> PurgeResult | None:
        label = queryset.model._meta.label
        try:
            result = delete_in_batches(
                queryset, batch_size=batch_size, max_seconds=get_settings()["PURGE_ADMIN_MAX_SECONDS"]
            )
            message = self._describe(result, queryset)
        except (TypeError, TransactionManagementError) as exc:
            self.message_user(
                request, gettext("Cannot purge these entries: %(reason)s") % {"reason": exc}, messages.ERROR
            )
            return None
        except Exception:  # noqa: BLE001 - a failed purge is a message, never a 500
            logger.exception("Admin purge of %s failed", label)
            self.message_user(
                request,
                gettext("The purge failed; see the log. Entries deleted before the error stay deleted."),
                messages.ERROR,
            )
            return None
        target = self._purge_target(request, required=False)
        if target is not None:
            target.run_after_purge()
        logger.info("Admin purge of %s by %s: %s rows deleted", label, request.user.get_username(), result.deleted)
        self.message_user(request, message, messages.SUCCESS)
        return result

    @staticmethod
    def _describe(result: PurgeResult, queryset) -> str:
        values = {
            "count": number_format(result.deleted, force_grouping=True),
            "seconds": number_format(result.elapsed, 1),
        }
        if result.done:
            return (
                ngettext(
                    "Deleted %(count)s entry in %(seconds)s s. Nothing is left to purge.",
                    "Deleted %(count)s entries in %(seconds)s s. Nothing is left to purge.",
                    result.deleted,
                )
                % values
            )
        left = queryset.order_by()[:REMAINING_COUNT_CAP].count()
        if left >= REMAINING_COUNT_CAP:
            values["left"] = gettext("more than %(count)s") % {
                "count": number_format(REMAINING_COUNT_CAP, force_grouping=True)
            }
        else:
            values["left"] = number_format(left, force_grouping=True)
        return (
            ngettext(
                "Deleted %(count)s entry in %(seconds)s s. Entries left: %(left)s. Run the action again.",
                "Deleted %(count)s entries in %(seconds)s s. Entries left: %(left)s. Run the action again.",
                result.deleted,
            )
            % values
        )
