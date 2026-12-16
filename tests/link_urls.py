"""URLconf of the link checker tests: ``tests.check_urls`` pages, except ``/noslash`` (APPEND_SLASH)."""

from django.urls import re_path

from tests.check_urls import page, robots_txt

urlpatterns = [
    re_path(r"^robots\.txt$", robots_txt),
    re_path(r"^(?!noslash$).*$", page),
]
