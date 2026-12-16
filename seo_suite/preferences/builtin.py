"""The preferences the package itself defines (registered from ``SeoSuiteConfig.ready``)."""

from __future__ import annotations

from django.utils.translation import gettext_lazy as _

from ..conf import get_settings
from .registry import PreferenceDefinition, preference_registry

#: ``NEWS_TITLE_SOURCE`` values.
NEWS_TITLE_SOURCES = (
    ("title", _("SEO title without the site suffix (recommended by Google)")),
    ("full_title", _("Full title, with the site suffix")),
    ("str", _("The item's text representation (str)")),
    ("field", _("A field of the item (named below)")),
)


def _indexnow_batch_size():
    from ..indexnow.config import indexnow_config

    return indexnow_config().batch_size


def _indexnow_pause():
    from ..indexnow.config import indexnow_config

    return indexnow_config().request_pause


def _indexnow_max_requests():
    from ..indexnow.config import indexnow_config

    return indexnow_config().max_requests_per_run


def _news_title_source():
    return get_settings()["NEWS_TITLE_SOURCE"]


def _news_title_field():
    return get_settings()["NEWS_TITLE_FIELD"]


def definitions() -> list[PreferenceDefinition]:
    from ..indexnow.config import MAX_PAUSE, MAX_REQUESTS_LIMIT, MAX_URLS_PER_REQUEST

    indexnow = _("IndexNow")
    news = _("News sitemap")
    return [
        PreferenceDefinition(
            key="INDEXNOW_BATCH_SIZE",
            kind="int",
            default=_indexnow_batch_size,
            min_value=1,
            max_value=MAX_URLS_PER_REQUEST,
            label=_("URLs per request"),
            help_text=_(
                "How many URLs one IndexNow request carries (also the rows one 'send' batch claims). "
                "The protocol allows at most 10,000. Settings: INDEXNOW['BATCH_SIZE']."
            ),
            section=indexnow,
        ),
        PreferenceDefinition(
            key="INDEXNOW_REQUEST_PAUSE",
            kind="float",
            default=_indexnow_pause,
            min_value=0,
            max_value=MAX_PAUSE,
            label=_("Pause between requests (seconds)"),
            help_text=_(
                "Waiting time between two requests of one run. Raise it if the endpoint answers "
                "429 Too Many Requests. Settings: INDEXNOW['REQUEST_PAUSE']."
            ),
            section=indexnow,
        ),
        PreferenceDefinition(
            key="INDEXNOW_MAX_REQUESTS",
            kind="int",
            default=_indexnow_max_requests,
            min_value=0,
            max_value=MAX_REQUESTS_LIMIT,
            label=_("Maximum requests per run"),
            help_text=_(
                "A run of 'seo_indexnow send' or 'submit' stops after this many requests and leaves "
                "the rest for the next run. 0: no limit. Settings: INDEXNOW['MAX_REQUESTS_PER_RUN']."
            ),
            section=indexnow,
        ),
        PreferenceDefinition(
            key="NEWS_TITLE_SOURCE",
            kind="choice",
            default=_news_title_source,
            choices=NEWS_TITLE_SOURCES,
            label=_("Title in news sitemaps"),
            help_text=_(
                "What <news:title> holds. Google asks for the title as it appears on the page, without "
                "the publication name. A news_title() method on the sitemap class wins over this. "
                "Settings: NEWS_TITLE_SOURCE."
            ),
            section=news,
        ),
        PreferenceDefinition(
            key="NEWS_TITLE_FIELD",
            kind="text",
            default=_news_title_field,
            max_length=64,
            pattern=r"[A-Za-z][A-Za-z0-9_]*",
            label=_("Title field"),
            help_text=_(
                "With 'A field of the item': the name of a text field (CharField or TextField) of the news "
                "model, e.g. headline. Properties and relations are not read; an empty or unusable name "
                "falls back to the SEO title. Settings: NEWS_TITLE_FIELD."
            ),
            section=news,
        ),
    ]


def register_builtin() -> None:
    for definition in definitions():
        if definition.key not in preference_registry:
            preference_registry.register(definition)
