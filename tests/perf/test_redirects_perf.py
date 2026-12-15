"""Performance of the redirect manager on the standard data set (rules: 10,000 small, 100,000 large).

The data set: the last 300 rows are regex rules, the rest exact rules over
3 sites plus all sites and 2 languages plus all languages, with 2,000 rules
that chain into another rule and 20 loops of three rules. Budgets are from the
F01 design; a budget is a failure threshold, not a target.
"""

from __future__ import annotations

import random
import statistics
import time

import pytest
from django.apps import apps as _apps
from django.http import HttpResponse, HttpResponseNotFound
from django.test import Client, RequestFactory, override_settings

from tests.perf.data import data_size
from tests.perf.harness import count_queries, peak_memory, time_rounds

if not _apps.is_installed("seo_suite.contrib.redirects"):
    pytest.skip("redirects contrib app not installed", allow_module_level=True)

REGEX_RULES = 300
CHAINS = 2000
LOOPS = 20
REQUESTS = 5000
SITES = (None, 1, 2, 3)
LANGUAGES = ("", "en", "ru")


def site_two(request):
    return 2


def _layout(count: int) -> tuple[int, int, int]:
    """First index of the chain block, of the loop block and of the regex rules."""
    regex_from = count - REGEX_RULES
    chains = min(CHAINS, regex_from // 4)
    return chains, chains + LOOPS * 3, regex_from


def _exact(i: int) -> str:
    return f"/old/section-{i % 50}/page-{i}"


def redirect_row(i: int, rng: random.Random, count: int):
    from seo_suite.contrib.redirects.models import Redirect

    chains, loops_end, regex_from = _layout(count)
    if i >= regex_from:
        k = i - regex_from
        row = Redirect(source=rf"/legacy-{k}/(\d+)", target=rf"/new/legacy/{k}/\1", match_type="regex")
    elif i < chains:  # chain: all sites and languages, into a rule further on
        row = Redirect(source=_exact(i), target=_exact(loops_end + i) + "/")
    elif i < loops_end:  # loops of three: a -> b -> c -> a
        start = chains + (i - chains) // 3 * 3
        row = Redirect(source=_exact(i), target=_exact(start + (i - start + 1) % 3))
    else:
        row = Redirect(
            source=_exact(i),
            target=f"/new/page-{i}/",
            site_id=SITES[i % 4],
            language=LANGUAGES[i % 3],
        )
    row.compute_keys()
    return row


@pytest.fixture
def redirect_data(perf_dataset, perf_db):
    from seo_suite.contrib.redirects.models import Redirect

    count = data_size("redirects")
    perf_dataset(Redirect, "redirects", lambda i, rng: redirect_row(i, rng, count))
    return count


def _p95(times: list[float]) -> float:
    return statistics.quantiles(times, n=20)[-1]


def _requests(paths: list[str]) -> list:
    factory = RequestFactory()
    return [factory.get(path) for path in paths]


def _added_latency(requests: list) -> float:
    from seo_suite.contrib.redirects.middleware import RedirectMiddleware

    middleware = RedirectMiddleware(lambda request: HttpResponseNotFound())
    times = []
    for request in requests:
        response = HttpResponseNotFound()
        start = time.perf_counter()
        middleware.process_response(request, response)
        times.append(time.perf_counter() - start)
    return _p95(times)


def _settings(**extra):
    from django.conf import settings

    return override_settings(SEO_SUITE={**settings.SEO_SUITE, "SITE_ID_RESOLVER": f"{__name__}.site_two", **extra})


def _paths(count: int, matched: bool) -> list[str]:
    _chains, loops_end, regex_from = _layout(count)
    rng = random.Random(1)
    if matched:  # rules for all sites and languages, or for site 2 in English
        pool = [i for i in range(loops_end, regex_from) if SITES[i % 4] in (None, 2) and LANGUAGES[i % 3] in ("", "en")]
        return [_exact(rng.choice(pool)) + "/" for _ in range(REQUESTS)]
    return [f"/missing/page-{rng.randrange(10**9)}/" for _ in range(REQUESTS)]


@pytest.mark.parametrize("cache_ttl", [0, 60], ids=["cache-off", "cache-on"])
@pytest.mark.parametrize("matched", [True, False], ids=["match", "no-match"])
def test_404_added_latency(redirect_data, perf_report, cache_ttl, matched):
    from django.core.cache import cache

    from seo_suite.contrib.redirects import lookup

    lookup.reset_regex_memo()
    cache.clear()
    paths = _paths(redirect_data, matched)
    if cache_ttl:
        paths = [paths[i % 200] for i in range(REQUESTS)]  # repeated paths: cache hits
    requests = _requests(paths)
    with _settings(CACHE_TTL=cache_ttl):
        if cache_ttl:
            _added_latency(requests[:200])  # fill the cache
        p95 = _added_latency(requests)
    # Misses are never cached (visitor paths would flood the cache), so a miss costs
    # the one indexed query with the cache on too and has the cache-off budget.
    budget = 0.0005 if cache_ttl and matched else 0.002
    label = f"404 added latency p95, {'match' if matched else 'no match'}, cache {'on' if cache_ttl else 'off'}"
    perf_report.add(label, f"{p95 * 1000:.3f} ms", f"≤ {budget * 1000:g} ms (fail > 5 ms)")
    assert p95 < 0.005


def test_200_adds_no_query(redirect_data, perf_report):
    from seo_suite.contrib.redirects.middleware import RedirectMiddleware

    middleware = RedirectMiddleware(lambda request: HttpResponse())
    request = RequestFactory().get(_exact(0))
    with _settings(REDIRECTS_REGEX=True, REDIRECTS_TRACK_HITS=True):
        _response, queries = count_queries(lambda: middleware.process_response(request, HttpResponse()))
    perf_report.add("queries the middleware adds to a 200", str(queries), "0")
    assert queries == 0


def test_regex_evaluation(redirect_data, perf_report):
    from seo_suite.contrib.redirects import lookup

    lookup.reset_regex_memo()
    path = "/" + "x" * 199  # 200 characters, no rule matches: every regex rule is tried
    with _settings(REDIRECTS_REGEX=True):
        rules = lookup.regex_rules()
        assert len(rules) == REGEX_RULES
        timing = time_rounds(lambda: lookup._regex_match(path, 2, "en"), rounds=200, warmup=5)
    perf_report.add(
        "300 regex rules on a 200-char path, median / worst",
        f"{timing.median * 1000:.3f} / {timing.worst * 1000:.3f} ms",
        "≤ 1 ms (fail > 3 ms)",
    )
    assert timing.median < 0.003


@pytest.mark.parametrize("regex", [True, False], ids=["with-regex", "no-regex"])
def test_check_command(redirect_data, perf_report, regex):
    from seo_suite.contrib.redirects.checker import check_redirects

    start = time.perf_counter()
    report = check_redirects(regex=regex)
    elapsed = time.perf_counter() - start
    _report, peak = peak_memory(lambda: check_redirects(regex=regex))
    loops = [f for f in report.errors if "loop" in f.message]
    chains = [f for f in report.warnings if f.message.startswith("chain")]
    budget = "≤ 60 s, ≤ 150 MB" if regex else "≤ 15 s"
    perf_report.add(
        f"check {'with regex' if regex else '--no-regex'}: time, peak Python memory, loops, chains",
        f"{elapsed:.2f} s, {peak / 2**20:.1f} MB, {len(loops)}, {len(chains)}",
        budget,
    )
    _chains, _loops_end, _regex_from = _layout(redirect_data)
    assert len(loops) == LOOPS  # a missed loop is a failure
    assert len(chains) >= _chains
    assert elapsed < (120 if regex else 30)


def test_admin_changelist(redirect_data, perf_report):
    from django.contrib.auth import get_user_model

    user, _created = get_user_model().objects.get_or_create(
        username="perf-admin", defaults={"is_staff": True, "is_superuser": True}
    )
    client = Client()
    client.force_login(user)
    url = "/admin/seo_suite_redirects/redirect/"
    last_page = max(1, min(500, redirect_data // 100) - 1)
    for label, params in (
        ("changelist", {}),
        ("search", {"q": "page-12345"}),
        (f"page {last_page}", {"p": str(last_page)}),
    ):
        timing = time_rounds(lambda params=params: client.get(url, params), rounds=3, warmup=1)
        assert client.get(url, params).status_code == 200
        perf_report.add(f"admin {label}, median", f"{timing.median:.3f} s", "≤ 1 s (fail > 3 s)")
        assert timing.median < 3
