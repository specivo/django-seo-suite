"""``AutoRedirectMixin``: a model opts in to automatic redirects by inheriting it.

Import it from ``seo_suite.contrib.redirects`` (loaded lazily) or from here, in
a ``models.py``: as an abstract model it can only be defined once the app
registry is loading models.
"""

from __future__ import annotations

from typing import ClassVar

from django.db import models

from . import auto


class AutoRedirectMixin(models.Model):
    """Create a 301 from the old URL to the new one when a save changes the URL of a live object.

    Set ``seo_redirect_fields`` to the fields that can change
    ``get_absolute_url()``; override :meth:`seo_is_live` for drafts and
    :meth:`seo_redirect_site_id` for site-scoped objects. The rule is written
    after the transaction commits; nothing is written on rollback. A failure
    (a broken ``get_absolute_url()``, a database error on the redirect table)
    is logged and never breaks the save.

    ``QuerySet.update()``, ``bulk_update()`` and fixture loading do not call
    ``save()`` and create no redirect: call ``record_url_change`` there.
    """

    #: Fields that can change ``get_absolute_url()``, e.g. ``("slug", "category")``.
    seo_redirect_fields: ClassVar[tuple[str, ...]] = ()

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if args:  # positional arguments: deprecated in Django 5.1, removed in 6.0
            names = ("force_insert", "force_update", "using", "update_fields")
            kwargs = {**dict(zip(names, args, strict=False)), **kwargs}
            args = ()
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            # Read twice (here and by Django): a generator would be empty the second time.
            update_fields = kwargs["update_fields"] = frozenset(update_fields)
        config = _config_for(type(self))
        pending = auto.before_save(self, config, update_fields, kwargs.get("using"))
        super().save(*args, **kwargs)
        auto.after_save(self, config, pending, update_fields)

    save.alters_data = True

    @classmethod
    def from_db(cls, db, field_names, values, **kwargs):
        # kwargs: fetch_mode from Django 6.1.
        instance = super().from_db(db, field_names, values, **kwargs)
        auto.take_snapshot(instance, field_names, values)
        return instance

    def refresh_from_db(self, using=None, fields=None, **kwargs):
        super().refresh_from_db(using=using, fields=fields, **kwargs)
        auto.update_snapshot(self, auto.refresh_fields_attnames(self, fields))

    def seo_is_live(self) -> bool:
        """Whether the object is public. Only a change between two live states gets a redirect."""
        return True

    def seo_redirect_site_id(self) -> int | None:
        """The site the redirect applies to; ``None`` (the default) for all sites."""
        return None


def _config_for(model) -> auto.AutoRedirectConfig:
    return auto.AutoRedirectConfig(
        fields=tuple(model.seo_redirect_fields),
        is_live=model.seo_is_live,
        site_id=model.seo_redirect_site_id,
    )
