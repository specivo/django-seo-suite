"""System checks for ``SEO_SUITE["INDEXNOW"]`` (imported into ``seo_suite.checks.ALL_CHECKS``).

==================  =======  ==========================================================================
ID                  Level    Condition
==================  =======  ==========================================================================
``seo_suite.E043``  Error    ``KEY`` is not 8 to 128 characters of ``A-Z a-z 0-9 -`` (IndexNow stays off)
``seo_suite.E044``  Error    ``INDEXNOW`` is malformed: not a dict, unknown key, bad ``ENDPOINT``,
                             ``KEY_LOCATION``, ``ENQUEUE_ON_SAVE``, ``TIMEOUT`` or ``MAX_AGE_DAYS``
``seo_suite.W043``  Warning  a key is set but no host can be built (no ``CANONICAL_DOMAIN``, no sites)
``seo_suite.W044``  Warning  a key is set but the key file is not served at ``/<KEY>.txt`` and no
                             ``KEY_LOCATION`` is set (``seo_suite.urls`` missing or under a prefix)
==================  =======  ==========================================================================

Messages never contain the key.
"""

from __future__ import annotations

from django.core import checks

from .config import indexnow_config


def check_indexnow_settings(app_configs=None, **kwargs):
    """``E043`` (the key) and ``E044`` (the rest of the dict)."""
    try:
        config = indexnow_config()
    except Exception as exc:  # noqa: BLE001 - a broken setting becomes a message
        return [checks.Error(f"SEO_SUITE['INDEXNOW'] cannot be read: {type(exc).__name__}", id="seo_suite.E044")]
    messages = [
        checks.Error(
            f"SEO_SUITE['INDEXNOW']: {problem}.",
            hint="Generate one with 'manage.py seo_indexnow genkey'. IndexNow is off until it is fixed.",
            id="seo_suite.E043",
        )
        for problem in config.key_problems
    ]
    messages += [
        checks.Error(
            f"SEO_SUITE['INDEXNOW']: {problem}.", hint="IndexNow is off until it is fixed.", id="seo_suite.E044"
        )
        for problem in config.problems
    ]
    return messages


def check_indexnow_config(app_configs=None, **kwargs):
    """``W043`` (no host) and ``W044`` (key file not served where engines look)."""
    from django.apps import apps

    from ..conf import get_settings
    from .building import key_file_path

    try:
        config = indexnow_config()
        if not config.enabled:
            return []
        messages = []
        if not get_settings()["CANONICAL_DOMAIN"] and not apps.is_installed("django.contrib.sites"):
            messages.append(
                checks.Warning(
                    "SEO_SUITE['INDEXNOW'] has a key but no host can be built for the URLs: nothing is submitted.",
                    hint="Set SEO_SUITE['CANONICAL_DOMAIN'] or install django.contrib.sites.",
                    id="seo_suite.W043",
                )
            )
        if not config.key_location and key_file_path(config) != f"/{config.key}.txt":
            messages.append(
                checks.Warning(
                    "The IndexNow key file is not served at /<KEY>.txt: seo_suite.urls is not in the URLconf, "
                    "or it is included under a prefix (then only URLs under that prefix can be submitted).",
                    hint="Include seo_suite.urls at the root: path('', include('seo_suite.urls')).",
                    id="seo_suite.W044",
                )
            )
        return messages
    except Exception as exc:  # noqa: BLE001 - e.g. a broken URLconf: reported by Django's own checks
        return [
            checks.Warning(
                f"The IndexNow configuration could not be checked ({type(exc).__name__}).", id="seo_suite.W044"
            )
        ]
