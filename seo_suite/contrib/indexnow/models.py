"""``PendingUrl``: one object or URL waiting to be sent to IndexNow.

No foreign keys, no ContentTypes and no signals, so deletes take Django's fast
path and ``delete_in_batches`` can purge it (``seo_purge indexnow``).
"""

from __future__ import annotations

from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _


class PendingUrl(models.Model):
    """A queued change: ``(section, object)`` rebuilt into URLs at send time, or a fixed ``url``."""

    id = models.BigAutoField(primary_key=True)
    #: sha256 hex of ``section|label|pk|site`` or of ``url|<url>|site``: one row per thing, collation-proof.
    dedupe_key = models.CharField(_("dedupe key"), max_length=64, unique=True)
    section = models.CharField(_("sitemap section"), max_length=64, blank=True, default="")
    object_label = models.CharField(_("model"), max_length=100, blank=True, default="")
    object_pk = models.CharField(_("object key"), max_length=64, blank=True, default="")
    #: A text column: 2048 characters exceed a VARCHAR on Oracle. NULL: no URL (a section row).
    url = models.TextField(_("URL"), null=True, blank=True)  # noqa: DJ001
    site_id = models.PositiveIntegerField(_("site id"), null=True, blank=True)
    queued_at = models.DateTimeField(_("queued at"), default=timezone.now, db_index=True)
    next_attempt_at = models.DateTimeField(_("next attempt at"), default=timezone.now, db_index=True)
    attempts = models.PositiveSmallIntegerField(_("failed attempts"), default=0)
    claimed_until = models.DateTimeField(_("claimed until"), null=True, blank=True)
    claim_token = models.CharField(_("claim token"), max_length=32, null=True, blank=True)  # noqa: DJ001 - Oracle

    class Meta:
        verbose_name = _("pending IndexNow URL")
        verbose_name_plural = _("pending IndexNow URLs")

    def __str__(self) -> str:
        if self.url:
            return self.url
        return f"{self.section}: {self.object_label} {self.object_pk}"
