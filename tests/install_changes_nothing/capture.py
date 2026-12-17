"""Record ``baseline/<variant>.json`` from the scenario (run on a 0.4.0 checkout).

Not collected by the suite (the file name doesn't match ``test_*.py``). To record
the baseline again, from a throwaway worktree of the tag::

    git worktree add <tmp> v0.4.0
    cp -r tests/install_changes_nothing <tmp>/tests/
    cd <tmp>
    for v in "" SEO_SUITE_TEST_SITES=1 SEO_SUITE_TEST_NO_CONTRIB=1 SEO_SUITE_TEST_PRO=1; do
        env $v SEO_SUITE_CAPTURE_DIR=<this directory>/baseline \\
            <venv>/bin/python -m pytest -q -p no:cacheprovider tests/install_changes_nothing/capture.py
    done

``python -m pytest`` puts the checkout first on ``sys.path``, so the 0.4.0
package is the one imported; the test asserts that.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from django.core.cache import cache
from django.db import transaction
from django.test import Client, override_settings

from . import scenario
from .normalise import normalise


@pytest.mark.django_db
def test_capture():
    import seo_suite

    target = os.environ.get("SEO_SUITE_CAPTURE_DIR")
    if not target:
        pytest.skip("set SEO_SUITE_CAPTURE_DIR to record the baseline")
    responses = {}
    with override_settings(**scenario.settings_overrides()):
        for case in scenario.active_cases():
            responses[case.name] = _render(case)
    out = Path(target) / f"{scenario.variant()}.json"
    payload = {"package_version": seo_suite.__version__, "responses": responses}
    out.write_text(json.dumps(payload, indent=1, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")


def _render(case) -> dict:
    from seo_suite.resolver import reset_resolver

    cache.clear()
    reset_resolver()
    try:
        with transaction.atomic():
            scenario.build_data()
            if case.setup is not None:
                case.setup()
            result = normalise(scenario.record(Client().get(case.path)))
            transaction.set_rollback(True)
    finally:
        cache.clear()
    return result
