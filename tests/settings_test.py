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
        -> PostgreSQL (needs psycopg installed)
    SEO_SUITE_TEST_DATABASE_URL=mysql://user:pass@127.0.0.1:3306/dbname
        -> MySQL or MariaDB (needs mysqlclient installed); the user must be
           allowed to create and drop the test database
    SEO_SUITE_TEST_DATABASE_URL=sqlite:///relative/file.sqlite3
    SEO_SUITE_TEST_DATABASE_URL=sqlite:////absolute/file.sqlite3?journal_mode=wal
        -> file-based SQLite; the file is the test database and is deleted and
           recreated by every run. journal_mode is applied to each connection
           (tests/conftest.py).

The drivers are installed for the test run only, never as a declared extra.
scripts/test-databases.sh runs the suite on each of these databases.
"""

import os
from urllib.parse import parse_qs, unquote, urlsplit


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
    # Redirect manager: its middleware is added below MIDDLEWARE.
    INSTALLED_APPS.append("seo_suite.contrib.redirects")

if _flag("SEO_SUITE_TEST_PRO"):
    INSTALLED_APPS.append("tests.fakepro")

# journal_mode values accepted for a file-based SQLite test database.
SQLITE_JOURNAL_MODES = ("delete", "truncate", "persist", "wal")


def _url_credentials(parts) -> dict:
    """Shared HOST/PORT/USER/PASSWORD/NAME keys of a server database URL."""
    if parts.query:
        raise ValueError(f"SEO_SUITE_TEST_DATABASE_URL: options are not supported here ({parts.query!r})")
    name = unquote(parts.path.lstrip("/"))
    if not name:
        raise ValueError("SEO_SUITE_TEST_DATABASE_URL: database name is missing")
    return {
        "NAME": name,
        "USER": unquote(parts.username or ""),
        "PASSWORD": unquote(parts.password or ""),
        "HOST": parts.hostname or "",
        "PORT": str(parts.port or ""),
    }


def _postgres_database(parts) -> dict:
    return {"ENGINE": "django.db.backends.postgresql", **_url_credentials(parts)}


def _mysql_database(parts) -> dict:
    # utf8mb4 for the connection and the test database: a server whose default
    # is latin1 (older MariaDB packages) would otherwise reject non-ASCII text.
    # The collation is left to the server, so its usual case-insensitive
    # default is what the suite runs against.
    return {
        "ENGINE": "django.db.backends.mysql",
        **_url_credentials(parts),
        "OPTIONS": {"charset": "utf8mb4"},
        "TEST": {"CHARSET": "utf8mb4"},
    }


def _sqlite_database(parts) -> dict:
    # sqlite:///relative/path and sqlite:////absolute/path, as dj-database-url.
    if parts.netloc:
        raise ValueError("SEO_SUITE_TEST_DATABASE_URL: a SQLite URL has no host (sqlite:///path)")
    path = unquote(parts.path[1:]) if parts.path.startswith("/") else ""
    if not path:
        raise ValueError("SEO_SUITE_TEST_DATABASE_URL: SQLite file path is missing (sqlite:///path)")
    query = parse_qs(parts.query)
    journal_mode = query.pop("journal_mode", [""])[-1].lower()
    if query:
        raise ValueError(f"SEO_SUITE_TEST_DATABASE_URL: unknown SQLite option(s) {sorted(query)}")
    if journal_mode and journal_mode not in SQLITE_JOURNAL_MODES:
        raise ValueError(f"SEO_SUITE_TEST_DATABASE_URL: journal_mode must be one of {SQLITE_JOURNAL_MODES}")
    database = {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": path,
        # Without TEST NAME Django tests SQLite in memory whatever NAME says.
        "TEST": {"NAME": path},
    }
    if journal_mode:
        # Not a Django key: tests/conftest.py reads it and sets the pragma on
        # every new connection (Django 4.2 has no SQLite init_command).
        database["TEST"]["JOURNAL_MODE"] = journal_mode
    return database


_DATABASE_BUILDERS = {
    "postgres": _postgres_database,
    "postgresql": _postgres_database,
    "mysql": _mysql_database,
    "sqlite": _sqlite_database,
}


def _database_from_url(url: str) -> dict:
    """Build a ``DATABASES`` entry from a ``postgres://``, ``mysql://`` or ``sqlite:///`` URL."""
    parts = urlsplit(url)
    builder = _DATABASE_BUILDERS.get(parts.scheme)
    if builder is None:
        raise ValueError(
            f"SEO_SUITE_TEST_DATABASE_URL: unsupported scheme {parts.scheme!r} (use postgres://, mysql:// or sqlite:///)"
        )
    return builder(parts)


# In-memory SQLite by default. SEO_SUITE_TEST_DATABASE_URL runs the suite on
# another database: PostgreSQL in CI, and locally also MySQL, MariaDB and
# file-based SQLite (scripts/test-databases.sh).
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

# Redirect manager: first in the list, so it sees every other middleware's final status.
if "seo_suite.contrib.redirects" in INSTALLED_APPS:
    MIDDLEWARE.insert(0, "seo_suite.contrib.redirects.middleware.RedirectMiddleware")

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

# --- IndexNow queue (seo_suite.contrib.indexnow): inert until a test sets SEO_SUITE["INDEXNOW"]["KEY"] ---
if not _flag("SEO_SUITE_TEST_NO_CONTRIB"):
    INSTALLED_APPS.append("seo_suite.contrib.indexnow")
