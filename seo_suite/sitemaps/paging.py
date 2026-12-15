"""Pages of a sitemap section: keyset boundaries and per-page ``lastmod``.

A section whose ``items()`` is a queryset with no ordering at all (neither
``order_by()`` nor ``Meta.ordering``) is listed by primary key. Its pages can then be cut by key instead of ``OFFSET``:

* the index reads each page with one aggregate over the next ``per_page`` keys
  (``SELECT COUNT, MAX(pk), MAX(CASE lastmod) FROM (... WHERE pk > previous
  ORDER BY pk LIMIT per_page)``): the page's last key and its ``lastmod`` in one
  query, with no ``COUNT`` of the whole section. The ``CASE`` keeps every engine
  on the primary-key range (a bare ``MAX(lastmod)`` with a ``WHERE`` on it can be
  turned into a backward scan of the lastmod index);
* a page view that has the boundaries (cached with the index, or passed by
  ``seo_sitemap build``) reads its rows with ``pk > a AND pk <= b``; without
  them it finds the page's first key with one key-only ``OFFSET`` probe.

A queryset ordered by something else (``Meta.ordering`` included), a sliced, distinct or combined queryset,
a model whose primary key is not a single integer (UUID, string, composite) and
a plain list are paged by Django's ``Paginator`` and get the section's
``lastmod`` on every page.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from django.core.paginator import EmptyPage, PageNotAnInteger
from django.db.models import Case, Count, F, Max, Q, QuerySet, When

from .lastmod import clean_lastmod, lastmod_cutoff


@dataclass
class SectionPages:
    """What the index needs about one section."""

    num_pages: int
    #: One cleaned ``lastmod`` (or ``None``) per page.
    lastmods: list = field(default_factory=list)
    #: The last primary key of pages 1 .. n-1 (the last page is open-ended), or
    #: ``None`` when the section cannot be paged by key.
    bounds: list | None = None


def keyset_source(items) -> QuerySet | None:
    """``items`` ordered by primary key, or ``None`` when it cannot be paged by key.

    An explicit ``order_by()`` other than the primary key opts out, and so does a
    model's ``Meta.ordering``: those sections keep the order 0.4.0 listed them in
    (Django's paginator). ``order_by("pk")`` opts such a model in.
    """
    if not isinstance(items, QuerySet) or not _integer_pk(items.model):
        return None
    query = items.query
    if query.is_sliced or query.distinct or query.combinator or query.extra_order_by:
        return None
    if query.order_by:
        pk_names = {"pk", items.model._meta.pk.name, items.model._meta.pk.attname}
        if len(query.order_by) != 1 or query.order_by[0] not in pk_names:
            return None
        return items
    if query.default_ordering and items.model._meta.ordering:
        return None
    return items.order_by("pk")


#: Primary-key field types paged by key: integers grow with inserts and have ``MAX()`` everywhere
#: (PostgreSQL has no ``max(uuid)``; random UUIDs would land inside existing pages).
_INTEGER_PK_TYPES = frozenset(
    {
        "AutoField",
        "BigAutoField",
        "SmallAutoField",
        "IntegerField",
        "BigIntegerField",
        "SmallIntegerField",
        "PositiveIntegerField",
        "PositiveBigIntegerField",
        "PositiveSmallIntegerField",
    }
)

#: Largest page number accepted; a bigger one is "no such page" (no ``OFFSET`` overflow).
MAX_PAGE = 1_000_000


def _integer_pk(model) -> bool:
    """Whether ``model`` has a single integer primary key (composite keys and UUIDs are not)."""
    pk = model._meta.pk
    while getattr(pk, "is_relation", False) and getattr(pk, "target_field", None) is not None:
        pk = pk.target_field  # a multi-table child: the parent's key
    get_type = getattr(pk, "get_internal_type", None)
    return get_type is not None and get_type() in _INTEGER_PK_TYPES


def scan_pages(source: QuerySet, per_page: int, lastmod_field: str | None, *, cleanup: bool = True) -> SectionPages:
    """Boundaries and ``lastmod`` of every page of a keyed ``source``: one query per page.

    ``cleanup`` (``SeoSitemap.lastmod_cleanup``): future values are left out and
    the page's value is cleaned. Without it a page's ``lastmod`` is its raw
    maximum, or ``None`` when one of its rows has no value.
    """
    aggregates = {"n": Count("pk"), "last": Max("pk")}
    now = None
    if lastmod_field and cleanup:
        cutoff, now = lastmod_cutoff(source.model, lastmod_field)
        output = source.model._meta.get_field(lastmod_field)
        aggregates["lm"] = Max(
            Case(When(**{f"{lastmod_field}__lte": cutoff}, then=F(lastmod_field)), output_field=output)
        )
    elif lastmod_field:
        aggregates["lm"] = Max(lastmod_field)
        aggregates["missing"] = Count("pk", filter=Q(**{f"{lastmod_field}__isnull": True}))
    lasts: list = []
    lastmods: list = []
    while True:
        window = source if not lasts else source.filter(pk__gt=lasts[-1])
        row = window[:per_page].aggregate(**aggregates)
        if not row["n"]:
            break
        lasts.append(row["last"])
        lastmods.append(_page_lastmod(row, lastmod_field, cleanup, now))
        if row["n"] < per_page:
            break
    if not lasts:
        return SectionPages(1, [None], [])
    return SectionPages(len(lasts), lastmods, lasts[:-1])


def _page_lastmod(row: dict, lastmod_field: str | None, cleanup: bool, now):
    if not lastmod_field:
        return None
    if cleanup:
        return clean_lastmod(row.get("lm"), now)
    return None if row.get("missing") else row.get("lm")


def page_rows(source: QuerySet, per_page: int, number, bounds: list | None) -> list:
    """Rows of page ``number`` (1-based) of a keyed ``source``.

    With ``bounds`` (from :func:`scan_pages`): ``pk > a AND pk <= b``; the last
    page is capped at ``per_page`` rows, since rows added after the boundaries
    were taken all land there. Without: one key-only probe for the page's first
    key. Raises Django's ``EmptyPage``/``PageNotAnInteger``.
    """
    if bounds is not None:
        number = validate_page(number, len(bounds) + 1)
        window = source
        if number > 1:
            window = window.filter(pk__gt=bounds[number - 2])
        if number <= len(bounds):
            return list(window.filter(pk__lte=bounds[number - 1]))
        return list(window[:per_page])
    number = validate_page(number, None)
    if number == 1:
        return list(source[:per_page])
    offset = (number - 1) * per_page
    first = list(source.values_list("pk", flat=True)[offset : offset + 1])
    if not first:
        raise EmptyPage("That page contains no results")
    return list(source.filter(pk__gte=first[0])[:per_page])


def validate_page(number, num_pages: int | None) -> int:
    """``number`` as an int in ``1 .. num_pages`` (no upper check for ``None``); Django's paginator errors otherwise."""
    try:
        value = int(number)
    except (TypeError, ValueError):
        raise PageNotAnInteger("That page number is not an integer") from None
    if value < 1 or value > MAX_PAGE or (num_pages is not None and value > num_pages):
        raise EmptyPage("That page contains no results")
    return value
