"""System checks of the admin preferences (IDs 018-019, foundation range).

- ``E018``: a registered preference's settings value fails its own validation.
- ``W018``: the settings value of a preference with code-defined choices (``NEWS_TITLE_FIELD``:
  ``news_title_fields`` of the news sitemaps) is not among them; it is ignored at runtime.
- ``E019``: ``LOCKED_PREFERENCES`` is not a list, tuple or set of strings.
- ``W019``: ``LOCKED_PREFERENCES`` names a key no preference is registered under.

Checks never query: the saved rows are validated on every read instead.
"""

from __future__ import annotations

from django.core import checks
from django.core.exceptions import ValidationError

from ..conf import get_settings
from .registry import preference_registry

TAG = "seo_suite"


def _load_urlconf() -> None:
    """Import the URLconf, so sitemap classes (and their ``news_title_fields``) are defined."""
    from django.urls import get_resolver

    try:
        get_resolver().url_patterns  # noqa: B018 - the import is the point
    except Exception:  # noqa: BLE001 - a broken URLconf is reported by Django's own checks
        return


def _not_a_choice(definition, value) -> checks.Warning:
    offered = ", ".join(repr(choice) for choice in definition.choice_values()) or "none"
    return checks.Warning(
        f"The settings value {value!r} of preference {definition.key} is not one of its choices ({offered}).",
        hint=("It is ignored. For NEWS_TITLE_FIELD, list the field in news_title_fields of the news sitemap class."),
        id="seo_suite.W018",
    )


def check_preference_defaults(app_configs=None, **kwargs):
    errors = []
    definitions = preference_registry.all()
    if any(callable(definition.choices) for definition in definitions):
        _load_urlconf()
    for definition in definitions:
        try:
            value = definition.settings_value()
            definition.validate(value)
        except ValidationError as exc:
            if callable(definition.choices) and exc.error_list[0].code == "invalid_choice":
                errors.append(_not_a_choice(definition, value))
                continue
            reason = "; ".join(str(message) for message in exc.messages)
            errors.append(
                checks.Error(
                    f"The settings value of preference {definition.key} is not valid: {reason}",
                    hint="Fix it in SEO_SUITE; see the preference's help text in the admin.",
                    id="seo_suite.E018",
                )
            )
        except Exception as exc:  # noqa: BLE001 - a broken default is reported, never raised
            errors.append(
                checks.Error(
                    f"The settings value of preference {definition.key} cannot be read: {type(exc).__name__}",
                    id="seo_suite.E018",
                )
            )
    return errors


def check_locked_preferences(app_configs=None, **kwargs):
    raw = get_settings().get("LOCKED_PREFERENCES")
    if raw is None:
        return []
    if isinstance(raw, str) or not isinstance(raw, (list, tuple, set, frozenset)):
        return [
            checks.Error(
                "SEO_SUITE['LOCKED_PREFERENCES'] must be a list of preference keys (or ['*']).",
                hint="A malformed value locks nothing.",
                id="seo_suite.E019",
            )
        ]
    if any(not isinstance(entry, str) for entry in raw):
        return [
            checks.Error(
                "SEO_SUITE['LOCKED_PREFERENCES'] entries must be strings.",
                hint="Entries that are not strings are ignored.",
                id="seo_suite.E019",
            )
        ]
    unknown = sorted(entry for entry in raw if entry != "*" and entry not in preference_registry)
    if not unknown:
        return []
    return [
        checks.Warning(
            f"SEO_SUITE['LOCKED_PREFERENCES'] names unknown preference(s): {', '.join(unknown)}.",
            hint=f"Known: {', '.join(preference_registry.keys()) or 'none'}.",
            id="seo_suite.W019",
        )
    ]


ALL_CHECKS = (check_preference_defaults, check_locked_preferences)


def register_checks() -> None:
    for check in ALL_CHECKS:
        checks.register(check, TAG)
