"""Seeded data generators and the standard data sizes of the performance tests.

Every generator takes the row number and a seeded ``random.Random``, so the
same size and seed always build the same rows. Rows are written with
``bulk_create`` in batches of :data:`BATCH_SIZE` and never held in one list.
"""

from __future__ import annotations

import hashlib
import os
import random
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

from django.db import models

# Small and large row counts of each standard data set. Results from different
# issues are comparable because they use these sizes.
SIZES: dict[str, tuple[int, int]] = {
    "redirects": (10_000, 100_000),
    "notfound": (100_000, 1_000_000),
    "purge": (100_000, 1_000_000),
    "sitemap_urls": (50_000, 1_000_000),
    "pages": (10_000, 100_000),
    "import_rows": (10_000, 100_000),
    "bulk_edit": (5_000, 50_000),
    # Adoption tools: records per side of seo_compare, paths of an in-process seo_snapshot.
    "compare_records": (100_000, 1_000_000),
    "snapshot_paths": (10_000, 100_000),
    # seo_check: URLs resolved, paths rendered in-process, pages through the site-wide rules.
    "check_urls": (100_000, 1_000_000),
    "check_render": (10_000, 100_000),
    "check_pages": (100_000, 1_000_000),
    # JSON-LD validation: blocks validated (all eight free profiles, 5 % broken).
    "jsonld_blocks": (100_000, 1_000_000),
    # Link checker: pages rendered in-process, ten links each (1,000,000 links at the large size).
    "link_pages": (10_000, 100_000),
}

# The batch size every bulk write of the package uses (SQLite parameter limit,
# MySQL max_allowed_packet).
BATCH_SIZE = 500

SIZE_ENV = "SEO_SUITE_PERF_SIZE"

# A fixed moment, so generated timestamps do not depend on when the run starts.
EPOCH = datetime(2026, 1, 1, tzinfo=timezone.utc)

RowFactory = Callable[[int, random.Random], models.Model]


def selected_size() -> str | int:
    """``small`` (default), ``large``, or a row count from ``SEO_SUITE_PERF_SIZE``."""
    value = os.environ.get(SIZE_ENV, "").strip().lower() or "small"
    if value in ("small", "large"):
        return value
    if value.isdigit() and int(value) > 0:
        return int(value)
    raise ValueError(f"{SIZE_ENV} must be small, large or a positive number of rows, not {value!r}")


def data_size(name: str) -> int:
    """Row count of the standard data set ``name`` at the selected size."""
    small, large = SIZES[name]
    size = selected_size()
    if isinstance(size, int):
        return size
    return small if size == "small" else large


def bulk_seed(
    model: type[models.Model],
    count: int,
    make_row: RowFactory,
    *,
    seed: int = 0,
    using: str = "default",
) -> int:
    """Insert ``count`` rows built by ``make_row(i, rng)``; return the number inserted."""
    rng = random.Random(seed)
    manager = model._default_manager.using(using)
    batch: list[models.Model] = []
    for i in range(count):
        batch.append(make_row(i, rng))
        if len(batch) == BATCH_SIZE:
            manager.bulk_create(batch, batch_size=BATCH_SIZE)
            batch = []
    if batch:
        manager.bulk_create(batch, batch_size=BATCH_SIZE)
    return count


def path_hash(path: str) -> str:
    """The 64-character hash 0.5.0 tables key long paths by."""
    return hashlib.sha256(path.encode()).hexdigest()


def perf_record_row(i: int, rng: random.Random) -> models.Model:
    """A 404-log-like row: a path, a hit count and two timestamps up to a year old."""
    from tests.testapp.models import PerfRecord

    path = f"/section-{rng.randrange(50)}/page-{i}/"
    last_seen = EPOCH - timedelta(seconds=rng.randrange(365 * 24 * 3600))
    return PerfRecord(
        path=path,
        path_hash=path_hash(path),
        hits=rng.randrange(1, 1000),
        first_seen=last_seen - timedelta(days=rng.randrange(30)),
        last_seen=last_seen,
    )


def page_row(i: int, rng: random.Random) -> models.Model:
    """A content page with an SEO mixin (``tests.testapp.models.Page``)."""
    from tests.testapp.models import Page

    return Page(
        title=f"Page {i} about topic {rng.randrange(1000)}",
        description="" if rng.random() < 0.3 else f"Description of page {i}.",
        slug=f"page-{i}",
    )
