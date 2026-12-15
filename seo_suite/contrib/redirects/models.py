"""The ``Redirect`` rule table.

Lookups never index the long ``source`` text: an exact rule is found by
``match_key`` (a SHA-256 of type, language and normalised source, computed in
Python, so byte-exact whatever the database collation) together with
``site_scope`` (0 for all sites, otherwise the site id). Both columns are
non-null, so the plain unique constraint on them holds on every database,
MySQL and MariaDB included, which ignore conditional unique constraints.

``match_key``, ``site_scope`` and ``target_key`` are derived columns:
:meth:`Redirect.compute_keys` sets them. ``save()`` and the manager's
``bulk_create()`` and ``bulk_update()`` call it; ``update(site_id=...)`` and
``update(target=...)`` write ``site_scope`` and ``target_key``; ``update()``
refuses ``source``, ``match_type`` and ``language``, which the match key derives
from (use ``save()`` or ``bulk_update()``). A check
constraint refuses a ``site_scope`` that disagrees with ``site_id``. The scope
column, its manager and the check come from the shared :mod:`seo_suite.site_scope`.
"""

from __future__ import annotations

import django
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from seo_suite.site_scope import SiteScopeMixin, SiteScopeQuerySet, site_scope, site_scope_check

from . import normalise

# Django 5.1 renamed CheckConstraint(check=...) to condition=; 6.0 removed check=.
_CHECK_KWARG = "condition" if django.VERSION >= (5, 1) else "check"


def check_constraint(condition: Q, name: str) -> models.CheckConstraint:
    """A ``CheckConstraint`` built with the keyword the running Django version accepts."""
    return models.CheckConstraint(name=name, **{_CHECK_KWARG: condition})


#: Columns the derived keys come from: an ``update()`` of them would leave the keys stale.
KEY_SOURCES = frozenset({"source", "match_type", "language"})


DERIVED = ("match_key", "site_scope", "target_key")


class RedirectQuerySet(SiteScopeQuerySet):
    """Keeps the derived columns (:data:`DERIVED`) in step on bulk writes."""

    def update(self, **kwargs):
        if "match_key" not in kwargs:  # bulk_update() passes the keys it computed
            stale = KEY_SOURCES & kwargs.keys()
            if stale:
                raise ValueError(
                    f"update() cannot change {', '.join(sorted(stale))}: the lookup keys derive from them; use save()"
                )
        if "target" in kwargs and "target_key" not in kwargs:
            if hasattr(kwargs["target"], "resolve_expression"):
                raise ValueError("update(target=<expression>) is not supported; use save()")
            kwargs["target_key"] = normalise.target_key(kwargs["target"])
        return super().update(**kwargs)  # SiteScopeQuerySet writes site_scope with site_id

    update.alters_data = True

    def bulk_create(self, objs, *args, **kwargs):
        objs = list(objs)
        for obj in objs:
            obj.compute_keys()
        if kwargs.get("update_fields"):
            kwargs["update_fields"] = _with_derived(kwargs["update_fields"])
        return super().bulk_create(objs, *args, **kwargs)

    bulk_create.alters_data = True

    def bulk_update(self, objs, fields, batch_size=None):
        objs = list(objs)
        for obj in objs:
            obj.compute_keys()
        return super().bulk_update(objs, _with_derived(fields), batch_size=batch_size)

    bulk_update.alters_data = True


def _with_derived(fields) -> list[str]:
    """``fields`` plus the derived columns when it writes a column they come from."""
    fields = list(fields)
    if set(fields) & (KEY_SOURCES | {"target", "site_id"}):
        fields += [name for name in DERIVED if name not in fields]
    return fields


class Redirect(SiteScopeMixin, models.Model):
    """One rule: a source path (or regex) answered with a redirect, 410 or 451 on a 404."""

    EXACT = normalise.EXACT
    REGEX = normalise.REGEX
    MATCH_TYPES = [(EXACT, _("Exact path")), (REGEX, _("Regular expression"))]

    STATUS_CHOICES = [
        (301, _("301 Moved Permanently")),
        (302, _("302 Found")),
        (307, _("307 Temporary Redirect")),
        (308, _("308 Permanent Redirect")),
        (410, _("410 Gone")),
        (451, _("451 Unavailable For Legal Reasons")),
    ]
    REDIRECT_STATUSES = frozenset({301, 302, 307, 308})
    NO_TARGET_STATUSES = frozenset({410, 451})

    source = models.CharField(
        _("source"),
        max_length=normalise.MAX_LENGTH,
        help_text=_("Path such as /old-page/ (no query string), or a regular expression for regex rules."),
    )
    match_type = models.CharField(_("match type"), max_length=8, choices=MATCH_TYPES, default=EXACT)
    match_key = models.CharField(max_length=64, editable=False)
    site_id = models.PositiveIntegerField(
        _("site id"),
        null=True,
        blank=True,
        validators=[MinValueValidator(1)],
        help_text=_("Leave blank to apply to all sites."),
    )
    language = models.CharField(
        _("language"), max_length=10, blank=True, help_text=_("Leave blank to apply to all languages.")
    )
    target = models.CharField(
        _("target"),
        max_length=normalise.MAX_LENGTH,
        blank=True,
        help_text=_("A path such as /new-page/ or a full http(s) URL. Leave blank for 410 and 451."),
    )
    target_key = models.CharField(max_length=64, blank=True, editable=False)
    status = models.PositiveSmallIntegerField(_("status"), choices=STATUS_CHOICES, default=301)
    keep_query = models.BooleanField(
        _("keep query string"), default=True, help_text=_("Append the visitor's query string to the target.")
    )
    enabled = models.BooleanField(_("enabled"), default=True)
    auto_created = models.BooleanField(_("created automatically"), default=False, editable=False)
    source_object = models.CharField(_("source object"), max_length=255, blank=True, editable=False)
    note = models.CharField(_("note"), max_length=255, blank=True)
    hits = models.PositiveBigIntegerField(_("hits"), default=0, editable=False)
    last_hit_at = models.DateTimeField(_("last hit"), null=True, blank=True, editable=False)
    created_at = models.DateTimeField(_("created"), auto_now_add=True)
    updated_at = models.DateTimeField(_("updated"), auto_now=True)

    objects = models.Manager.from_queryset(RedirectQuerySet, "RedirectManager")()

    class Meta:
        app_label = "seo_suite_redirects"
        verbose_name = _("redirect")
        verbose_name_plural = _("redirects")
        permissions = [("change_regex_redirect", _("Can add and change regex redirects"))]
        constraints = [
            # Non-null columns only: enforced on every database (no condition, no NULL).
            models.UniqueConstraint(fields=["match_key", "site_scope"], name="redirect_unique_key_scope"),
            site_scope_check("redirect_scope_matches_site"),
            check_constraint(Q(match_type__in=[normalise.EXACT, normalise.REGEX]), name="redirect_match_type"),
            check_constraint(Q(status__in=[301, 302, 307, 308, 410, 451]), name="redirect_status"),
        ]
        indexes = [
            models.Index(fields=["match_type", "enabled"], name="redirect_type_enabled"),
            models.Index(fields=["target_key"], name="redirect_target_key"),
        ]

    def __str__(self) -> str:
        return f"{self.source} → {self.target or self.status}"

    def save(self, *args, **kwargs) -> None:
        self.compute_keys()
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            derived = {"source", "language", "match_key", "site_scope", "target_key"}
            kwargs["update_fields"] = set(update_fields) | derived
        super().save(*args, **kwargs)

    @property
    def is_regex(self) -> bool:
        return self.match_type == self.REGEX

    def compute_keys(self) -> None:
        """Normalise ``source`` and ``language`` and set the derived key columns.

        Raises ``ValueError`` for an exact source that is not a path.
        """
        self.language = normalise.normalise_language(self.language)
        if self.match_type == self.EXACT:
            self.source = normalise.normalise_path(self.source)
        self.match_key = normalise.match_key(self.match_type, self.language, self.source)
        self.site_scope = site_scope(self.site_id)
        self.target_key = normalise.target_key(self.target)

    def clean(self) -> None:
        from .validation import validate_rule

        validate_rule(self, raise_errors=True)


class NotFoundPath(models.Model):
    """One row per site and normalised path that ended in a 404 no rule handled (the 404 log).

    Aggregated, not one row per request: a repeat raises ``hits`` and moves
    ``last_seen``. Only the path, the site id, the counts and the times are
    stored: never an IP address, a user agent, a referrer or a query string.
    ``path_key`` is a SHA-256 of the site and the path computed in Python
    (byte-exact under any collation); it is the only unique column. No foreign
    keys point at this table and no signal listens to it, so ``seo_purge``
    deletes it in plain batches.
    """

    path_key = models.CharField(max_length=64, unique=True, editable=False)
    path = models.CharField(_("path"), max_length=500, editable=False)
    site_id = models.PositiveIntegerField(_("site id"), null=True, blank=True, editable=False)
    hits = models.PositiveBigIntegerField(_("hits"), default=1, editable=False)
    first_seen = models.DateTimeField(_("first seen"), editable=False)
    last_seen = models.DateTimeField(_("last seen"), editable=False)
    ignored = models.BooleanField(
        _("ignored"), default=False, help_text=_("Hidden from the default list; hits are still counted.")
    )

    class Meta:
        app_label = "seo_suite_redirects"
        verbose_name = _("404 path")
        verbose_name_plural = _("404 log")
        # (last_seen, id): retention, pruning, the over-cap trim and the admin's
        # "-last_seen, -pk" order all walk it in index order, PostgreSQL included.
        indexes = [models.Index(fields=["last_seen", "id"], name="notfound_last_seen_id")]

    def __str__(self) -> str:
        return self.path


class RedirectImport(models.Model):
    """The progress of one import (F09), so a run stopped by its time budget continues later.

    One row per import started in the admin (chunked, one slice per request) or by
    ``seo_import`` (keyed by the file's SHA-256, so the same command line run again
    from cron continues where it stopped). Short-lived: finished rows and their
    stored uploads are removed by ``seo_purge imports`` after a day. Integer key, no
    foreign keys and no signals, so the purge deletes it in plain batches.
    """

    PHASE_ROWS = "rows"
    PHASE_SWEEP = "sweep"
    PHASE_DONE = "done"

    token = models.CharField(max_length=32, unique=True, editable=False)
    user_id = models.PositiveIntegerField(null=True, blank=True, editable=False)
    kind = models.CharField(max_length=20, default="redirects", editable=False)
    file_name = models.CharField(max_length=255, blank=True, editable=False)
    original_name = models.CharField(max_length=255, blank=True, editable=False)
    fingerprint = models.CharField(max_length=64, blank=True, editable=False)
    options_key = models.CharField(max_length=64, blank=True, editable=False)
    options = models.JSONField(default=dict, editable=False)
    phase = models.CharField(max_length=8, default=PHASE_ROWS, editable=False)
    next_row = models.PositiveBigIntegerField(default=1, editable=False)
    sweep_after_pk = models.PositiveBigIntegerField(default=0, editable=False)
    sweep_high_pk = models.PositiveBigIntegerField(default=0, editable=False)
    counts = models.JSONField(default=dict, editable=False)
    errors = models.JSONField(default=list, editable=False)
    created_at = models.DateTimeField(auto_now_add=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True, editable=False)
    finished_at = models.DateTimeField(null=True, blank=True, editable=False)
    #: An admin request runs a slice only after claiming it until this time (one slice at a time).
    slice_until = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        app_label = "seo_suite_redirects"
        verbose_name = _("redirect import")
        verbose_name_plural = _("redirect imports")
        # The purge's age field (seo_purge imports, check W011).
        indexes = [models.Index(fields=["updated_at"], name="redirectimport_updated")]

    def __str__(self) -> str:
        return self.original_name or self.token

    @property
    def finished(self) -> bool:
        return self.phase == self.PHASE_DONE
