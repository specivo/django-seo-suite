"""Micro-benchmark of ``RobotsTagMiddleware``.

Run: ``.venv/bin/python -m pytest -m perf tests/perf/test_robots_header_perf.py -q -s``.

Each case measures what the middleware adds to one response: the time of a
request through the middleware minus the time of the same view called directly
(both build a fresh ``HttpResponse``), best of several rounds, the two
alternating. The design's budgets are below; a case fails at twice its budget,
when any query runs, or when the middleware logs an error (a swallowed exception
would also make it look faster). The database is reachable during the timing, so
a query would really run and be counted.

The "reported" cases have no budget: they show what an unanchored pattern costs
on a long path, which visitors choose (check ``W035`` warns about a leading ``.*``).
"""

from __future__ import annotations

import logging
import time

import pytest
from django.db import connection
from django.http import HttpResponse
from django.test import RequestFactory, override_settings

from seo_suite.context import _CACHE_ATTR
from seo_suite.metadata import SeoMetadata
from seo_suite.middleware import RobotsTagMiddleware

ITERATIONS = 20_000
ROUNDS = 5
PATH = "/blog/2026/12/a-post-about-robots/"
LONG_PATH = "/" + "segment/" * 290  # about 2.3 KB
HTML = "text/html"


def _rules(count: int, template: str = r"^/section-{i}/") -> list[dict]:
    return [{"pattern": template.format(i=i), "robots": "noindex"} for i in range(count)]


def _html_view(request):
    return HttpResponse("<html></html>")


def _app_header_view(request):
    response = HttpResponse("<html></html>")
    response["X-Robots-Tag"] = "noarchive"
    return response


# case -> (SEO_SUITE, view, path, host, attached robots or None, budget in seconds or None)
CASES = {
    "nothing configured": ({}, _html_view, PATH, None, None, 3e-6),
    "guard on": ({"INDEXING_GUARD": True}, _html_view, PATH, None, None, 5e-6),
    "guard on, app set the header": ({"INDEXING_GUARD": True}, _app_header_view, PATH, None, None, 5e-6),
    "guard on, host list, host matches": (
        {"INDEXING_GUARD": True, "INDEXING_GUARD_HOSTS": ["a.example", "b.example", ".staging.example"]},
        _html_view,
        PATH,
        "www.staging.example",
        None,
        5e-6,
    ),
    "10 rules, no match": ({"ROBOTS_HEADER_RULES": _rules(10)}, _html_view, PATH, None, None, 20e-6),
    "50 rules, no match": ({"ROBOTS_HEADER_RULES": _rules(50)}, _html_view, PATH, None, None, 80e-6),
    "50 rules, last matches, narrowed to HTML": (
        {"ROBOTS_HEADER_RULES": [*_rules(49), {"pattern": r"^/blog/", "robots": "noindex", "content_types": [HTML]}]},
        _html_view,
        PATH,
        None,
        None,
        80e-6,
    ),
    "50 rules, no match, long path": ({"ROBOTS_HEADER_RULES": _rules(50)}, _html_view, LONG_PATH, None, None, 80e-6),
    "metadata step, metadata attached": (
        {"ROBOTS_HEADER_FROM_METADATA": True},
        _html_view,
        PATH,
        None,
        "noindex, follow",
        10e-6,
    ),
    "reported: 50 unanchored literals, long path": (
        {"ROBOTS_HEADER_RULES": _rules(50, "/section-{i}/")},
        _html_view,
        LONG_PATH,
        None,
        None,
        None,
    ),
    "reported: 1 leading .* rule, long path": (
        {"ROBOTS_HEADER_RULES": [{"pattern": r".*/draft-0/", "robots": "noindex"}]},
        _html_view,
        LONG_PATH,
        None,
        None,
        None,
    ),
}


def _request(path: str, host: str | None, attach: str | None):
    extra = {"HTTP_HOST": host} if host else {}
    request = RequestFactory().get(path, **extra)
    if attach is not None:
        setattr(request, _CACHE_ATTR, SeoMetadata.partial(robots=attach).finalize())
    return request


def _per_call(fn, request, iterations: int) -> float:
    start = time.perf_counter()
    for _ in range(iterations):
        fn(request)
    return (time.perf_counter() - start) / iterations


@pytest.mark.parametrize("case", list(CASES))
def test_added_time_per_response(case, django_db_blocker, caplog):
    conf, view, path, host, attach, budget = CASES[case]
    iterations = ITERATIONS if budget is not None else 200
    request = _request(path, host, attach)
    queries = []
    with (
        django_db_blocker.unblock(),
        override_settings(SEO_SUITE=conf, ALLOWED_HOSTS=["*"]),
        connection.execute_wrapper(lambda execute, *args: queries.append(args) or execute(*args)),
        caplog.at_level(logging.ERROR, logger="seo_suite"),
    ):
        middleware = RobotsTagMiddleware(view)
        middleware(request)  # warm: compile the rules, fill the value caches
        with_middleware, bare = float("inf"), float("inf")
        for _round in range(ROUNDS):  # alternate, so drift hits both
            with_middleware = min(with_middleware, _per_call(middleware, request, iterations))
            bare = min(bare, _per_call(view, request, iterations))
    added = max(with_middleware - bare, 0.0)
    label = f"budget {budget * 1e6:.0f} µs" if budget is not None else "no budget"
    print(f"\n{case:<46} added {added * 1e6:9.2f} µs ({label}, view alone {bare * 1e6:.2f} µs)")
    assert queries == []
    assert not caplog.records, [record.getMessage() for record in caplog.records]
    if budget is not None:
        assert added < 2 * budget
