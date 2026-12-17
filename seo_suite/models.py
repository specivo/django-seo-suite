"""Core models.

The package keeps the SEO *metadata* layer model-free (the mixins are abstract),
but the database-backed **robots.txt** workflow lives here: one table where each
row is a retained version, with a single active version served per site. This is
deliberately standalone — it does not go through the SEO metadata resolver.
"""

from __future__ import annotations

from django.db import IntegrityError, models, router, transaction
from django.utils import timezone
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from .conf import get_settings
from .site_scope import SiteScopeMixin, site_scope, site_scope_check


class RobotsTxt(SiteScopeMixin, models.Model):
    """A single version of ``robots.txt``.

    Each edit is a new row, so the full history is retained. Exactly one row per
    ``site_id`` is active (the served version). Switching is done via
    :meth:`activate`, and the single-active invariant is enforced at the database
    level by a unique constraint on ``active_marker`` (NULL for inactive rows,
    a per-scope value for the active one). This works on every Django-supported
    backend, because unique constraints allow multiple NULLs but only one of each
    non-NULL value.

    Version numbers are unique per scope, also enforced by the database: a
    unique constraint on ``(site_scope, version)``, where ``site_scope`` is 0 for
    all sites and otherwise the site id (see :mod:`seo_suite.site_scope`), so it
    holds on every database, MySQL and MariaDB included.
    """

    # How many numbers save() tries when a concurrent add took the one it read.
    VERSION_ATTEMPTS = 5

    version = models.PositiveIntegerField(
        default=1, editable=False, help_text=_("Per-site version number, assigned automatically.")
    )
    content = models.TextField(blank=True, help_text=_("The robots.txt body."))
    is_active = models.BooleanField(default=False, db_index=True, help_text=_("The version currently served."))
    site_id = models.PositiveIntegerField(
        null=True,
        blank=True,
        db_index=True,
        help_text=_("Leave blank to apply to all sites."),
    )
    label = models.CharField(max_length=255, blank=True, help_text=_("Short name, e.g. 'Block /staging'."))
    note = models.TextField(blank=True, help_text=_("Why this change was made (shown in history)."))
    created_by = models.CharField(max_length=150, blank=True, help_text=_("Username of who created this version."))
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    activated_at = models.DateTimeField(null=True, blank=True, help_text=_("When this version was made live."))
    # Enforces "one active per site" at the DB level: NULL for inactive rows (many
    # allowed), a per-scope value for the single active row. Maintained by save().
    # null=True is required (not blank ""): the unique constraint must treat
    # inactive rows as DISTINCT, which only NULL gives — multiple "" would collide.
    active_marker = models.CharField(max_length=64, null=True, blank=True, editable=False)  # noqa: DJ001

    class Meta:
        app_label = "seo_suite"
        verbose_name = _("robots.txt version")
        verbose_name_plural = _("robots.txt versions")
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["site_id", "is_active"])]
        constraints = [
            models.UniqueConstraint(
                fields=["active_marker"],
                name="seo_suite_robots_single_active_per_scope",
            ),
            # site_scope, not the nullable site_id: NULLs never collide in a unique constraint.
            models.UniqueConstraint(
                fields=["site_scope", "version"],
                name="seo_suite_robots_unique_scope_version",
            ),
            site_scope_check("seo_suite_robots_scope_matches_site"),
        ]

    def __str__(self) -> str:
        scope = gettext("site %(id)s") % {"id": self.site_id} if self.site_id is not None else gettext("all sites")
        state = gettext("active") if self.is_active else gettext("inactive")
        return gettext("robots.txt v%(version)s (%(scope)s, %(state)s)") % {
            "version": self.version,
            "scope": scope,
            "state": state,
        }

    def save(self, *args, **kwargs):
        keep_version = kwargs.pop("_keep_version", False)
        # Keep the uniqueness marker in lock-step with is_active/site_id. A second
        # active row for the same scope now raises IntegrityError instead of
        # silently creating a duplicate, even when activate() is bypassed.
        self.active_marker = self._active_marker_value()
        update_fields = kwargs.get("update_fields")
        if (
            update_fields is not None
            and ("is_active" in update_fields or "site_id" in update_fields)
            and "active_marker" not in update_fields
        ):
            kwargs["update_fields"] = list(update_fields) + ["active_marker"]
        if self._state.adding and not keep_version:
            self._insert_with_next_version(*args, **kwargs)
        else:
            super().save(*args, **kwargs)

    def _insert_with_next_version(self, *args, **kwargs) -> None:
        """Insert with the scope's next version number, retrying on a collision.

        The scope's rows are locked before the maximum is read, but with no rows
        there is nothing to lock, so two concurrent first versions can read the
        same number. The unique constraint refuses the second insert; it is then
        retried, in a fresh savepoint, with the next free number.
        """
        using = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        floor = 0
        for attempt in range(1, self.VERSION_ATTEMPTS + 1):
            try:
                with transaction.atomic(using=using):
                    self._lock_scope(self.site_id, using)
                    self.version = max(self._next_version(self.site_id, using), floor + 1)
                    super().save(*args, **kwargs)
                return
            except IntegrityError:
                # Anything but a taken version number (e.g. a second active row) is not ours to retry.
                if attempt == self.VERSION_ATTEMPTS or not self._version_taken(using):
                    raise
                floor = self.version

    def _version_taken(self, using) -> bool:
        # The same test as the unique constraint, so the retry agrees with it.
        scope = site_scope(self.site_id)
        return type(self).objects.using(using).filter(site_scope=scope, version=self.version).exists()

    def _active_marker_value(self) -> str | None:
        if not self.is_active:
            return None
        return "global" if self.site_id is None else f"site:{self.site_id}"

    @classmethod
    def _lock_scope(cls, site_id, using) -> None:
        """Lock the scope's rows until the transaction ends (a no-op on SQLite)."""
        rows = cls.objects.using(using).select_for_update().filter(site_scope=site_scope(site_id))
        list(rows.values_list("pk", flat=True))

    @classmethod
    def _next_version(cls, site_id, using=None) -> int:
        qs = cls.objects.using(using) if using else cls.objects
        current = qs.filter(site_scope=site_scope(site_id)).aggregate(m=models.Max("version"))["m"]
        return (current or 0) + 1

    def activate(self, username: str = "") -> None:
        """Make this version the live one for its site; deactivate siblings.

        Raises ``IntegrityError`` when a concurrent activation for the same scope
        won the race; the database constraint keeps one active version either way.
        """
        using = self._state.db or router.db_for_write(type(self), instance=self)
        with transaction.atomic(using=using):
            self._lock_scope(self.site_id, using)
            # Deactivate the current active sibling first (clearing its marker) so the
            # unique constraint doesn't trip when this row becomes active.
            (
                type(self)
                .objects.using(using)
                .filter(site_scope=site_scope(self.site_id), is_active=True)
                .exclude(pk=self.pk)
                .update(is_active=False, active_marker=None)
            )
            self.is_active = True
            self.activated_at = timezone.now()
            if username and not self.created_by:
                self.created_by = username
            self.save(using=using, update_fields=["is_active", "activated_at", "created_by", "active_marker"])
            # Takes effect when the surrounding transaction commits.
            invalidate_robots_cache(self.site_id, using=using)

    @classmethod
    def get_active(cls, site_id=None) -> RobotsTxt | None:
        """Active version for ``site_id``, falling back to the global one."""
        active = cls.objects.filter(is_active=True)
        row = active.filter(site_id=site_id).first()
        if row is None and site_id is not None:
            row = active.filter(site_id__isnull=True).first()
        return row

    def render_body(self) -> str:
        """The stored body (or the fallback when blank), without ``Sitemap:`` lines."""
        if self.content.strip():
            return _normalise(self.content)
        return fallback_body()

    def render(self, request=None) -> str:
        """The served body: content (or fallback) plus any ``Sitemap:`` lines, lines naming hidden sitemaps left out."""
        return without_hidden_sitemaps(compose(self.render_body(), sitemap_lines(request)))


def _normalise(body: str) -> str:
    return body.rstrip("\n") + "\n"


def fallback_body() -> str:
    """``ROBOTS_TXT_FALLBACK``, served when no version is active (or content is blank)."""
    return _normalise(get_settings()["ROBOTS_TXT_FALLBACK"])


def sitemap_lines(request=None) -> list[str]:
    """One ``Sitemap:`` line per ``ROBOTS_SITEMAP_URLS`` entry, built for ``request``.

    Relative entries are made absolute like canonical URLs, so ``CANONICAL_DOMAIN``
    and ``FORCE_HTTPS_CANONICAL`` apply. These lines depend on the request host, so
    they are never part of the cached body.
    """
    urls = get_settings()["ROBOTS_SITEMAP_URLS"] or []
    if not urls:
        return []
    from .canonical import make_canonicalizer
    from .providers import Context

    canonicalize = make_canonicalizer(Context(request=request))
    return [f"Sitemap: {canonicalize(url)}" for url in urls]


def compose(body: str, lines: list[str]) -> str:
    """Join a body (as returned by :meth:`RobotsTxt.render_body`) and extra lines."""
    return body + "".join(f"{line}\n" for line in lines)


def without_hidden_sitemaps(text: str) -> str:
    """``text`` without the lines that name a hidden sitemap (``SITEMAP_HIDDEN``), whatever their key.

    Applied to what is served, so it covers every version (also those saved
    before hidden sitemaps were configured) and cached bodies. Without
    ``SITEMAP_HIDDEN`` the text is returned as it is, byte for byte.
    """
    if not get_settings().get("SITEMAP_HIDDEN"):
        return text
    from .sitemaps.hidden import strip_hidden_sitemap_lines

    return strip_hidden_sitemap_lines(text)


def invalidate_robots_cache(site_id, using=None) -> None:
    """Expire the cached rendered robots.txt bodies once the transaction commits."""
    from .cache import invalidate_robots

    invalidate_robots(site_id, using=using)


class Preference(SiteScopeMixin, models.Model):
    """A value saved on the "SEO Suite preferences" admin page (see :mod:`seo_suite.preferences`).

    One row per registered key and scope: ``site_id`` NULL for all sites, otherwise a
    site id (only for definitions with ``per_site``). The value is JSON text, decoded
    and validated on every read; features never query this table, they call
    :func:`seo_suite.preferences.get`. With no row, every value is the ``SEO_SUITE``
    settings value.
    """

    key = models.CharField(_("key"), max_length=64)
    site_id = models.PositiveIntegerField(
        _("site id"), null=True, blank=True, help_text=_("Leave blank to apply to all sites.")
    )
    value = models.TextField(_("value"), help_text=_("The saved value as JSON."))
    updated_at = models.DateTimeField(_("updated at"), default=timezone.now, editable=False)
    updated_by = models.CharField(_("updated by"), max_length=150, blank=True)

    class Meta:
        app_label = "seo_suite"
        verbose_name = _("SEO Suite preference")
        verbose_name_plural = _("SEO Suite preferences")
        ordering = ["key", "site_scope"]
        constraints = [
            # site_scope, not the nullable site_id: NULLs never collide in a unique constraint.
            models.UniqueConstraint(fields=["key", "site_scope"], name="seo_suite_preference_unique_key_scope"),
            site_scope_check("seo_suite_preference_scope_matches_site"),
        ]

    def __str__(self) -> str:
        scope = gettext("site %(id)s") % {"id": self.site_id} if self.site_id is not None else gettext("all sites")
        return f"{self.key} ({scope})"
