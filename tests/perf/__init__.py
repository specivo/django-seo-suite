"""Local performance tests: marker ``perf``, deselected by default.

Run them on a real database file or server, never on in-memory SQLite::

    SEO_SUITE_TEST_DATABASE_URL=sqlite:///perf.sqlite3?journal_mode=wal \
        python -m pytest -m perf tests/perf -q

``SEO_SUITE_PERF_SIZE`` picks the data size: ``small`` (default), ``large``,
or a number of rows used for every data set (a quick smoke run).
"""
