"""Performance of automatic redirects: the after-commit work on the standard rule data set.

Every rule of the data set (10,000 small, 100,000 large) points at one moved
page, the worst case for flattening: one ``UPDATE`` rewrites all of them.
Budget from the design: at most 5 statements and 1 s.
"""

from __future__ import annotations

import time

import pytest
from django.apps import apps as _apps
from django.db import connection
from django.test.utils import CaptureQueriesContext

from tests.perf.data import data_size

if not _apps.is_installed("seo_suite.contrib.redirects"):
    pytest.skip("redirects contrib app not installed", allow_module_level=True)

MOVED = "/moved-page/"


def pointing_row(i: int, rng):
    from seo_suite.contrib.redirects.models import Redirect

    row = Redirect(source=f"/legacy/{i}", target=MOVED, site_id=None, language="")
    row.compute_keys()
    return row


def test_flatten_every_rule_into_the_new_url(perf_dataset, perf_db, perf_report):
    from seo_suite.contrib.redirects import auto
    from seo_suite.contrib.redirects.models import Redirect

    count = data_size("redirects")
    perf_dataset.invalidate(Redirect)  # the redirect manager's tests may have built their own rows
    perf_dataset(Redirect, "redirects", pointing_row)
    try:
        change = auto._prepare(MOVED, "/new-place/", None, "", "perf.page:1")
        started = time.perf_counter()
        with CaptureQueriesContext(connection) as ctx:
            auto._apply_change(change)
        elapsed = time.perf_counter() - started
        # Transaction control (BEGIN, savepoints) is not a statement on the table.
        statements = [
            q["sql"] for q in ctx.captured_queries if q["sql"].split()[0] in ("SELECT", "INSERT", "UPDATE", "DELETE")
        ]
        queries = len(statements)
        moved = Redirect.objects.filter(target="/new-place/").count()
    finally:
        perf_dataset.invalidate(Redirect)
    perf_report.add("rules pointing at the new URL", str(moved), f"= {count} + the new rule")
    perf_report.add("after-commit statements", str(queries), "≤ 5")
    perf_report.add("after-commit time", f"{elapsed:.3f} s", "≤ 1 s")
    assert moved == count + 1
    assert queries <= 5
    assert elapsed <= 1.0
