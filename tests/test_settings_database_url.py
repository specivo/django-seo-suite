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


def test_mysql_url_uses_utf8mb4():
    db = _database_from_url("mysql://root:s%40cret@127.0.0.1:33306/seo_suite")
    assert db == {
        "ENGINE": "django.db.backends.mysql",
        "NAME": "seo_suite",
        "USER": "root",
        "PASSWORD": "s@cret",
        "HOST": "127.0.0.1",
        "PORT": "33306",
        "OPTIONS": {"charset": "utf8mb4"},
        "TEST": {"CHARSET": "utf8mb4"},
    }


@pytest.mark.parametrize(
    ("url", "path"),
    [
        ("sqlite:///tmp-dir/seo.sqlite3", "tmp-dir/seo.sqlite3"),
        ("sqlite:////var/tmp/seo.sqlite3", "/var/tmp/seo.sqlite3"),
    ],
)
def test_sqlite_file_url_is_the_test_database(url, path):
    # Without TEST NAME Django would run the tests in memory.
    db = _database_from_url(url)
    assert db == {"ENGINE": "django.db.backends.sqlite3", "NAME": path, "TEST": {"NAME": path}}


def test_sqlite_journal_mode_is_set_by_the_init_command():
    db = _database_from_url("sqlite:////var/tmp/seo.sqlite3?journal_mode=WAL")
    assert db["TEST"] == {"NAME": "/var/tmp/seo.sqlite3"}
    assert db["OPTIONS"] == {"init_command": "PRAGMA journal_mode=wal"}


@pytest.mark.parametrize(
    "url",
    [
        "oracle://u:p@h/db",
        "postgres://u:p@h:5432/",
        "mysql://u:p@h/",
        "sqlite://",
        "sqlite:///seo.sqlite3?journal_mode=off",
        "sqlite:///seo.sqlite3?timeout=5",
        "sqlite://host/seo.sqlite3",
        "postgres://u:p@h:5432/db?sslmode=require",
    ],
)
def test_invalid_url_is_rejected(url):
    with pytest.raises(ValueError):
        _database_from_url(url)
