"""Test settings for django-seo-suite.

The installed-apps set is configurable through environment variables so the CI
matrix can exercise the package with the Sites framework on/off and with the
optional contrib apps on/off:

    SEO_SUITE_TEST_SITES=1      -> add django.contrib.sites (+ SITE_ID)
    SEO_SUITE_TEST_SEOPATH=1    -> add seo_suite.contrib.seopath
    SEO_SUITE_TEST_SEOOBJECT=1  -> add seo_suite.contrib.seoobject
    SEO_SUITE_TEST_PRO=1        -> add tests.fakepro (extension-point probe app)

The database is in-memory SQLite unless SEO_SUITE_TEST_DATABASE_URL is set:

    SEO_SUITE_TEST_DATABASE_URL=postgres://user:pass@host:5432/dbname
        -> run against PostgreSQL (needs psycopg installed)
"""

import os
from urllib.parse import unquote, urlsplit


def _flag(name: str) -> bool:
    return os.environ.get(name, "") not in ("", "0", "false", "False")


SECRET_KEY = "seo-suite-test-secret-key"

INSTALLED_APPS = [
    "django.contrib.contenttypes",
    "django.contrib.auth",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.admin",
    "seo_suite",
    "tests.testapp",
]

if _flag("SEO_SUITE_TEST_SITES"):
    INSTALLED_APPS.insert(0, "django.contrib.sites")
    SITE_ID = 1

# Optional contrib apps are installed by default for the full local test run;
# the CI matrix sets SEO_SUITE_TEST_NO_CONTRIB=1 to prove the package works
# without them (see also tests/settings_minimal.py).
if not _flag("SEO_SUITE_TEST_NO_CONTRIB"):
    INSTALLED_APPS.append("seo_suite.contrib.seopath")
    INSTALLED_APPS.append("seo_suite.contrib.seoobject")

if _flag("SEO_SUITE_TEST_PRO"):
    INSTALLED_APPS.append("tests.fakepro")

def _database_from_url(url: str) -> dict:
    """Build a PostgreSQL ``DATABASES`` entry from ``postgres://user:pass@host:port/name``."""
    parts = urlsplit(url)
    if parts.scheme not in ("postgres", "postgresql"):
        raise ValueError(f"SEO_SUITE_TEST_DATABASE_URL: unsupported scheme {parts.scheme!r} (use postgres://)")
    name = unquote(parts.path.lstrip("/"))
    if not name:
        raise ValueError("SEO_SUITE_TEST_DATABASE_URL: database name is missing")
    return {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": name,
        "USER": unquote(parts.username or ""),
        "PASSWORD": unquote(parts.password or ""),
        "HOST": parts.hostname or "",
        "PORT": str(parts.port or ""),
    }


# In-memory SQLite by default. CI sets SEO_SUITE_TEST_DATABASE_URL to run the
# suite against PostgreSQL (unique constraints with NULLs, select_for_update).
_database_url = os.environ.get("SEO_SUITE_TEST_DATABASE_URL", "")
if _database_url:
    DATABASES = {"default": _database_from_url(_database_url)}
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": ":memory:",
        }
    }

MIDDLEWARE = [
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
]

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "seo_suite.context.seo",
            ],
        },
    }
]

CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
    }
}

USE_TZ = True
USE_I18N = True
LANGUAGE_CODE = "en"
LANGUAGES = [
    ("en", "English"),
    ("ru", "Russian"),
    ("th", "Thai"),
]

ROOT_URLCONF = "tests.urls"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

SEO_SUITE = {
    "DEFAULTS": {
        "title_suffix": " | Example",
        "robots": "index,follow",
    },
}

# --- non-production indexing guard ---
# RobotsTagMiddleware is installed for the whole suite: with the guard off (the
# default) it must leave every response untouched. tests/test_guard.py turns it on.
MIDDLEWARE = ["seo_suite.middleware.RobotsTagMiddleware", *MIDDLEWARE]
