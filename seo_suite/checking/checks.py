"""System checks for ``SEO_SUITE["CHECKS"]``: ``E050`` and ``W050`` (in ``seo_suite.checks.ALL_CHECKS``)."""

from __future__ import annotations

from django.core import checks


def check_seo_check_settings(app_configs=None, **kwargs) -> list[checks.CheckMessage]:
    """E050: a ``CHECKS`` value ``seo_check`` cannot use; W050: an unknown key, rule or severity (ignored)."""
    from .config import settings_errors, settings_warnings

    messages: list[checks.CheckMessage] = [
        checks.Error(
            f"SEO_SUITE['CHECKS']: {problem}.",
            hint="seo_check falls back to the default for this value and refuses to run until it is fixed.",
            id="seo_suite.E050",
        )
        for problem in settings_errors()
    ]
    messages += [
        checks.Warning(
            f"SEO_SUITE['CHECKS']: {problem}; it is ignored.",
            hint="Run 'manage.py seo_check --list-rules' for the rule ids (an extension's rules included).",
            id="seo_suite.W050",
        )
        for problem in settings_warnings()
    ]
    return messages
