"""Read-only admin of the IndexNow queue, with "Send one batch now" for hosts without cron."""

from __future__ import annotations

import dataclasses
import logging

from django.contrib import admin, messages
from django.core.paginator import Paginator
from django.db import connections
from django.utils.functional import cached_property
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from seo_suite.admin_actions import PurgeActionsMixin
from seo_suite.indexnow.config import indexnow_config
from seo_suite.indexnow.tuning import Pacer, tuning

from .models import PendingUrl
from .sending import Outcome, SendReport, send_batch, with_timeout

logger = logging.getLogger("seo_suite")

#: Seconds one request of the admin action may wait for the endpoint.
ADMIN_TIMEOUT = 10
#: Most rows one admin click sends (fewer when the batch size preference is smaller: one POST a click).
ADMIN_ROWS = 500
# The longest pause between two POSTs of one admin click: the click is a web request.
ADMIN_MAX_PAUSE = 2.0
# The most POSTs of one admin click; the rows left unsent stay queued.
ADMIN_MAX_REQUESTS = 10
#: Rows the changelist counts at most (the queue can be large; COUNT(*) is not free).
COUNT_CAP = 10_000


class CappedCountPaginator(Paginator):
    """Counts at most :data:`COUNT_CAP` rows, so a big queue does not cost a full ``COUNT(*)``."""

    @cached_property
    def count(self):
        return len(self.object_list.values_list("pk", flat=True)[:COUNT_CAP])


@admin.register(PendingUrl)
class PendingUrlAdmin(PurgeActionsMixin, admin.ModelAdmin):
    purge_target = "indexnow"
    list_display = ("__str__", "queued_at", "attempts", "next_attempt_at", "claimed_until")
    list_filter = ("section",)
    ordering = ("-pk",)
    show_full_result_count = False
    paginator = CappedCountPaginator
    actions = ["send_one_batch"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        # The rows are read-only; the change permission only gates the send action.
        return obj is None and super().has_change_permission(request, obj)

    def get_readonly_fields(self, request, obj=None):
        return [field.name for field in self.model._meta.fields]

    @admin.action(description=_("Send one batch now (IndexNow)"), permissions=["change"])
    def send_one_batch(self, request, queryset):
        """Claim and post one small batch of due rows (Django asks for a ticked row; which one does not matter)."""
        if not indexnow_config().enabled:
            self.message_user(
                request, gettext("IndexNow is not configured: set SEO_SUITE['INDEXNOW']['KEY']."), messages.ERROR
            )
            return
        if any(connection.settings_dict.get("ATOMIC_REQUESTS") for connection in connections.all()):
            # ATOMIC_REQUESTS: no outbound call inside a transaction.
            self.message_user(
                request,
                gettext("Not sent: this request runs in a transaction (ATOMIC_REQUESTS). Use the command."),
                messages.ERROR,
            )
            return
        try:
            settings = tuning()
            settings = dataclasses.replace(
                settings,
                pause=min(settings.pause, ADMIN_MAX_PAUSE),
                max_requests=min(settings.max_requests or ADMIN_MAX_REQUESTS, ADMIN_MAX_REQUESTS),
            )
            report = send_batch(
                config=with_timeout(indexnow_config(), ADMIN_TIMEOUT),
                rows=min(ADMIN_ROWS, settings.batch_size),
                report=SendReport(pacer=Pacer(settings)),
            )
        except Exception:  # noqa: BLE001 - an admin click never ends in a 500
            logger.exception("seo_suite: IndexNow admin send failed")
            self.message_user(request, gettext("Sending failed; see the server log."), messages.ERROR)
            return
        logger.info("seo_suite: IndexNow batch sent from the admin by %s", request.user.get_username())
        self.message_user(request, *_message(report))


def _message(report) -> tuple[str, int]:
    params = {"urls": report.urls_sent, "rows": report.rows_done, "requests": report.requests}
    if report.outcome is Outcome.NOTHING:
        return gettext("Nothing is due."), messages.INFO
    if report.outcome is Outcome.KEY_REJECTED:
        return gettext("The endpoint says the key is not valid (HTTP 403). Is the key file served?"), messages.ERROR
    if report.outcome in (Outcome.BACKED_OFF, Outcome.OUT_OF_TIME):
        return gettext(
            "The endpoint asked to wait or did not answer; the URLs will be retried later."
        ), messages.WARNING
    return gettext(
        "Sent %(urls)s URL(s) in %(requests)s request(s); %(rows)s queued change(s) done."
    ) % params, messages.SUCCESS
