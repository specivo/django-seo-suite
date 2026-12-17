"""Cost of reading admin preferences (``seo_suite.preferences.get``).

Measured on a database file or server, autocommit:

- a warm read (process memo): time per call, no query;
- a read after the memo expired, served by the shared cache snapshot: no query;
- a cold read (no memo, no cache entry) with 200 saved rows: one query.

Budgets: warm read <= 5 microseconds, no query once warm; cold read <= 20 ms, one query.
"""

from __future__ import annotations

import time

import pytest
from django.core.cache import cache

from seo_suite import preferences
from seo_suite.models import Preference
from seo_suite.preferences import PreferenceDefinition, store
from tests.perf.harness import count_queries

pytestmark = pytest.mark.perf

ROWS = 200


@pytest.fixture
def rows(perf_db):
    Preference.objects.all().delete()
    for index in range(ROWS - 1):
        key = f"PERF_{index}"
        preferences.register(PreferenceDefinition(key=key, kind="int", default=0), replace=True)
        Preference.objects.create(key=key, value=str(index))
    preferences.set_value("INDEXNOW_BATCH_SIZE", 500)
    store.reset()
    cache.clear()
    yield
    Preference.objects.all().delete()
    store.reset()


def test_warm_read(rows, perf_report):
    preferences.get("INDEXNOW_BATCH_SIZE")
    calls = 100_000
    started = time.perf_counter()
    _value, queries = count_queries(lambda: [preferences.get("INDEXNOW_BATCH_SIZE") for _ in range(calls)])
    per_call = (time.perf_counter() - started) / calls
    perf_report.add("preferences.get, warm (memo)", f"{per_call * 1e6:.2f} us/call, {queries} queries", "<= 5 us, 0")
    assert queries == 0 and per_call <= 5e-6


def test_read_after_memo_expiry_uses_the_shared_snapshot(rows, perf_report, monkeypatch):
    preferences.get("INDEXNOW_BATCH_SIZE")
    store.reset()  # another process: no memo, same cache
    started = time.perf_counter()
    value, queries = count_queries(lambda: preferences.get("INDEXNOW_BATCH_SIZE"))
    elapsed = time.perf_counter() - started
    perf_report.add(
        f"preferences.get, memo expired ({ROWS} rows)", f"{elapsed * 1e3:.2f} ms, {queries} queries", "0 queries"
    )
    assert value == 500 and queries == 0


def test_cold_read(rows, perf_report):
    started = time.perf_counter()
    value, queries = count_queries(lambda: preferences.get("INDEXNOW_BATCH_SIZE"))
    elapsed = time.perf_counter() - started
    perf_report.add(
        f"preferences.get, cold ({ROWS} rows)", f"{elapsed * 1e3:.2f} ms, {queries} query", "<= 20 ms, 1 query"
    )
    assert value == 500 and queries == 1 and elapsed <= 0.02
