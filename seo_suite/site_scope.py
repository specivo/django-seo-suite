"""A non-null site scope column, so "all sites" rows can be unique on every database.

Rows for all sites store ``site_id = NULL``. A unique constraint never treats two
NULLs as equal, and a conditional one (``condition=Q(site_id__isnull=True)``) is
not created on MySQL or MariaDB (system check ``models.W036``). So models with an
"all sites" scope keep a second column, ``site_scope``: ``0`` for all sites,
otherwise the site id. Plain unique constraints on ``site_scope`` hold on every
database.

The column is derived from ``site_id`` and kept in step with it:

- ``save()`` and ``bulk_create()`` fill it (``SiteScopeField.pre_save``);
- ``save(update_fields=[..., "site_id"])`` writes it too (``SiteScopeMixin.save``);
- ``QuerySet.update(site_id=...)`` and ``bulk_update(..., ["site_id"])`` through the
  model's manager write it too (``SiteScopeQuerySet``);
- a check constraint (:func:`site_scope_check`) makes the database refuse any
  other write that leaves the two columns out of step, and a site id of 0, which
  would fall into the all-sites scope.

This module is imported by model modules only: it defines an abstract model, so
importing it needs the app registry to be ready.
"""

from __future__ import annotations

import django
from django.db import models
from django.db.models import F, Q
from django.db.models.functions import Coalesce
from django.utils.translation import gettext_lazy as _

__all__ = [
    "ALL_SITES_SCOPE",
    "SiteScopeField",
    "SiteScopeManager",
    "SiteScopeMixin",
    "SiteScopeQuerySet",
    "site_scope",
    "site_scope_check",
]

#: ``site_scope`` of a row that applies to all sites (``site_id`` NULL).
ALL_SITES_SCOPE = 0


def site_scope(site_id: int | None) -> int:
    """The scope column value for ``site_id``: 0 for all sites, otherwise the site id."""
    return ALL_SITES_SCOPE if site_id is None else site_id


def site_scope_check(name: str) -> models.CheckConstraint:
    """A check constraint that keeps ``site_scope`` equal to ``site_id`` (0 when NULL).

    It also refuses ``site_id = 0``, whose rows would share the all-sites scope.
    """
    # site_id__isnull=False keeps the second branch FALSE, not UNKNOWN, for a NULL
    # site_id: a CHECK passes on UNKNOWN, so (NULL, 5) would otherwise be accepted.
    condition = Q(site_id__isnull=True, site_scope=ALL_SITES_SCOPE) | Q(
        site_id__isnull=False, site_id__gte=1, site_scope=F("site_id")
    )
    # Django 5.1 renamed ``check=`` to ``condition=`` (6.0 drops ``check=``); 4.2 knows only ``check=``.
    keyword = "condition" if django.VERSION >= (5, 1) else "check"
    # Through full_clean() only site 0 can fail it (validate_constraints() derives
    # site_scope first), so the message speaks of that case.
    return models.CheckConstraint(
        name=name,
        violation_error_message=_("Site 0 is not a valid site: leave the site blank to apply to all sites."),
        **{keyword: condition},
    )


class SiteScopeField(models.PositiveIntegerField):
    """``site_scope``: derived from the model's ``site_id`` whenever the row is written."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("default", ALL_SITES_SCOPE)
        kwargs.setdefault("editable", False)
        kwargs.setdefault("verbose_name", _("site"))
        super().__init__(*args, **kwargs)

    def pre_save(self, model_instance, add):
        # Called by save() and by bulk_create(), so both store the derived value.
        value = site_scope(model_instance.site_id)
        setattr(model_instance, self.attname, value)
        return value


def _scope_expression(value):
    """The ``site_scope`` to write next to ``site_id = value`` in an UPDATE."""
    if hasattr(value, "resolve_expression"):
        return Coalesce(value, ALL_SITES_SCOPE, output_field=models.PositiveIntegerField())
    return site_scope(value)


class SiteScopeQuerySet(models.QuerySet):
    """Writes ``site_scope`` whenever an update or bulk update writes ``site_id``."""

    def update(self, **kwargs):
        if "site_id" in kwargs and "site_scope" not in kwargs:
            # site_scope goes first in the SET list: MySQL and MariaDB assign left to
            # right, so an expression such as F("site_id") + 1 placed after site_id
            # would read the new site_id there (and the old one everywhere else).
            kwargs = {"site_scope": _scope_expression(kwargs["site_id"]), **kwargs}
        return super().update(**kwargs)

    update.alters_data = True

    def bulk_update(self, objs, fields, batch_size=None):
        fields = list(fields)
        if "site_id" in fields:
            objs = list(objs)
            for obj in objs:
                obj.site_scope = site_scope(obj.site_id)
            if "site_scope" not in fields:
                fields.append("site_scope")
        return super().bulk_update(objs, fields, batch_size=batch_size)

    bulk_update.alters_data = True

    def bulk_create(self, objs, *args, **kwargs):
        # An upsert that rewrites site_id must rewrite the scope with it, and its
        # conflict target is the unique constraint, which names site_scope.
        update_fields = kwargs.get("update_fields")
        if update_fields and "site_id" in update_fields and "site_scope" not in update_fields:
            kwargs["update_fields"] = [*update_fields, "site_scope"]
        unique_fields = kwargs.get("unique_fields")
        if unique_fields and "site_id" in unique_fields:
            kwargs["unique_fields"] = [
                "site_scope" if name == "site_id" else name for name in unique_fields if name != "site_scope"
            ]
        return super().bulk_create(objs, *args, **kwargs)

    bulk_create.alters_data = True


SiteScopeManager = models.Manager.from_queryset(SiteScopeQuerySet, "SiteScopeManager")


class SiteScopeMixin(models.Model):
    """Abstract base for a model with a nullable ``site_id`` and an "all sites" scope.

    Adds the ``site_scope`` column and the manager that keeps it in step. The
    concrete model declares its unique constraints on ``site_scope`` (never on the
    nullable ``site_id``) and adds :func:`site_scope_check` to its constraints.
    """

    site_scope = SiteScopeField()

    objects = SiteScopeManager()

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        # update_fields is read from the keyword only: positional save() arguments
        # are deprecated since Django 5.1 and removed in 6.0. A positional
        # update_fields with site_id is refused by the check constraint.
        update_fields = kwargs.get("update_fields")
        if update_fields is not None and "site_id" in update_fields and "site_scope" not in update_fields:
            kwargs["update_fields"] = [*update_fields, "site_scope"]
        super().save(*args, **kwargs)

    def validate_constraints(self, exclude=None):
        # site_scope is never a form field, so a ModelForm excludes it, and Django
        # would skip every constraint that names it. It is derived from site_id:
        # validate those constraints whenever site_id itself is validated.
        if exclude and "site_scope" in exclude and "site_id" not in exclude:
            exclude = set(exclude) - {"site_scope"}
        self.site_scope = site_scope(self.site_id)
        super().validate_constraints(exclude=exclude)
