"""URLs for the core app. Include in your root urlconf to serve robots.txt::

    from django.urls import include, path

    urlpatterns = [
        # ...
        path("", include("seo_suite.urls")),
    ]

The same include serves the IndexNow key file ``/<KEY>.txt`` once
``SEO_SUITE["INDEXNOW"]["KEY"]`` is set; until then that pattern matches nothing.
"""

from django.urls import path

from .views import RobotsTxtView

app_name = "seo_suite"

urlpatterns = [
    path("robots.txt", RobotsTxtView.as_view(), name="robots_txt"),
]

# --- IndexNow key file (matches only the configured key; nothing without one) ---
from .indexnow.views import CONVERTER_NAME, IndexNowKeyView, register_converter  # noqa: E402

register_converter()
urlpatterns += [path(f"<{CONVERTER_NAME}:key>", IndexNowKeyView.as_view(), name="indexnow_key")]
