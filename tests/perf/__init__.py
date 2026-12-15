"""Local performance tests: marker ``perf``, deselected by default.

Run them on a real database file or server, never on in-memory SQLite::

    SEO_SUITE_TEST_DATABASE_URL=sqlite:///perf.sqlite3?journal_mode=wal \
        python -m pytest -m perf tests/perf -q

The SQLite file is deleted and recreated by the run; run perf tests on
their own (not mixed with the normal suite), because the data they seed is
committed and stays for the session. A killed WAL run can leave
``perf.sqlite3-wal`` and ``-shm`` behind: delete them with the file.

``SEO_SUITE_PERF_SIZE`` picks the data size: ``small`` (default), ``large``,
or a number of rows used for every data set (a quick smoke run).
"""
