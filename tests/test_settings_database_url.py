"""The SEO_SUITE_TEST_DATABASE_URL switch in tests/settings_test.py."""

import pytest

from tests.settings_test import _database_from_url


def test_postgres_url_is_split_into_django_settings():
    db = _database_from_url("postgres://seo%40user:p%2Fss@db.example:6543/seo_suite")
    assert db == {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": "seo_suite",
        "USER": "seo@user",
        "PASSWORD": "p/ss",
        "HOST": "db.example",
        "PORT": "6543",
    }


def test_postgresql_scheme_and_default_port():
    db = _database_from_url("postgresql://u@localhost/name")
    assert db["PORT"] == ""
    assert db["PASSWORD"] == ""
    assert db["HOST"] == "localhost"


@pytest.mark.parametrize("url", ["mysql://u:p@h/db", "postgres://u:p@h:5432/"])
def test_invalid_url_is_rejected(url):
    with pytest.raises(ValueError):
        _database_from_url(url)
