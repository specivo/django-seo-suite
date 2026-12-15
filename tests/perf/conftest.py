"""Fixtures of the performance tests (see tests/perf/__init__.py).

- ``perf_db``: database access with autocommit and no test transaction. Rows
  stay for the rest of the session, so a data set is built once per size.
- ``perf_dataset``: builds a standard data set unless the table already holds
  it; ``perf_dataset.invalidate(model)`` after a test that changed it.
- ``perf_report``: collects measurements; printed as a table at the end.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pytest
from django.db import connections

from tests.perf.data import RowFactory, bulk_seed, data_size, selected_size
from tests.perf.harness import describe_database

PERF_DIR = Path(__file__).resolve().parent
_REPORT_KEY = pytest.StashKey["PerfReport"]()


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config, items):
    # Every test in this directory is a perf test, so the default
    # ``-m "not perf"`` always deselects it, whether or not the module says so.
    for item in items:
        if PERF_DIR in Path(item.path).resolve().parents:
            item.add_marker(pytest.mark.perf)


def _pytest_django_sets_up_default(items) -> bool:
    """Whether a selected test makes pytest-django create the test database.

    The same rule pytest-django applies: a ``django_db`` marker, a database
    fixture, or a Django ``TransactionTestCase`` (``TestCase`` included).
    """
    from django.test import TransactionTestCase

    for item in items:
        test_cls = getattr(item, "cls", None)
        if test_cls is not None and issubclass(test_cls, TransactionTestCase):
            return True
        if item.get_closest_marker("django_db"):
            return True
        if {"db", "transactional_db", "live_server"} & set(getattr(item, "fixturenames", ())):
            return True
    return False


@pytest.fixture(scope="session")
def perf_test_database(request, django_db_setup, django_db_blocker):
    """Create the test database when no non-perf test in the session asked for one.

    pytest-django sets up only the databases that tests marked ``django_db``
    (or using ``db``) need. Perf tests use neither, because both wrap the test
    in a transaction or flush every table after it.
    """
    from django.test.utils import setup_databases, teardown_databases

    connection = connections["default"]
    config = None
    with django_db_blocker.unblock():
        in_memory = connection.vendor == "sqlite" and connection.is_in_memory_db()
        if not in_memory and not _pytest_django_sets_up_default(request.session.items):
            config = setup_databases(verbosity=0, interactive=False, aliases={"default"}, serialized_aliases=set())
    yield
    if config is not None:
        with django_db_blocker.unblock():
            teardown_databases(config, verbosity=0)


@pytest.fixture
def perf_db(perf_test_database, django_db_blocker):
    """The default connection, in autocommit, outside any test transaction.

    Skips on in-memory SQLite: it shows no lock contention and no I/O.
    Nothing is rolled back or flushed: a test that changes a data set
    invalidates it (``perf_dataset.invalidate``) or puts it back.
    """
    with django_db_blocker.unblock():
        connection = connections["default"]
        if connection.vendor == "sqlite" and connection.is_in_memory_db():
            pytest.skip("perf tests need a database file or server: set SEO_SUITE_TEST_DATABASE_URL")
        yield connection


class PerfDataset:
    """Build standard data sets once per session and size."""

    def __init__(self):
        self._built: dict[tuple[type, str], int] = {}

    def __call__(self, model, name: str, make_row: RowFactory, *, seed: int = 0) -> int:
        count = data_size(name)
        key = (model, name)
        if self._built.get(key) == count and model._base_manager.count() == count:
            return count
        self._empty(model)
        bulk_seed(model, count, make_row, seed=seed)
        self._built[key] = count
        return count

    def invalidate(self, model) -> None:
        """Forget every data set of ``model``; the next request rebuilds it."""
        for key in [key for key in self._built if key[0] is model]:
            del self._built[key]

    @staticmethod
    def _empty(model) -> None:
        # The queryset's direct SQL delete: no signals, no rows loaded. A plain
        # delete() loads every row while any post_delete receiver listens.
        queryset = model._base_manager.all()
        queryset._raw_delete(queryset.db)


@pytest.fixture(scope="session")
def perf_dataset():
    return PerfDataset()


@dataclass
class PerfReport:
    """Measurements of a run, printed as the table a resolve note records."""

    rows: list[tuple[str, str, str, str]] = field(default_factory=list)
    database: str = ""

    def add(self, measurement: str, result: str, budget: str = "", size: str = "") -> None:
        self.rows.append((measurement, size or str(selected_size()), result, budget))


@pytest.fixture
def perf_report(request, perf_db) -> PerfReport:
    report = request.config.stash.setdefault(_REPORT_KEY, PerfReport())
    if not report.database:
        report.database = describe_database()
    return report


def pytest_terminal_summary(terminalreporter, config):
    report = config.stash.get(_REPORT_KEY, None)
    if not report or not report.rows:
        return
    terminalreporter.section("performance results")
    terminalreporter.write_line(f"database: {report.database}")
    terminalreporter.write_line("| Measurement | Data size | Result | Budget |")
    terminalreporter.write_line("|---|---|---|---|")
    for row in report.rows:
        terminalreporter.write_line("| " + " | ".join(row) + " |")
