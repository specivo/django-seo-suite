"""Database capabilities that decide whether a test's assertion can hold.

The suite runs on SQLite, PostgreSQL, MySQL and MariaDB (tests/settings_test.py).
"""

import pytest
from django.db import connection

# MySQL and MariaDB have no partial indexes: Django does not create a unique
# constraint with a condition there (system check models.W036), so only
# full_clean() keeps all-sites rows unique.
SUPPORTS_CONDITIONAL_UNIQUE = connection.features.supports_partial_indexes

needs_conditional_unique = pytest.mark.skipif(
    not SUPPORTS_CONDITIONAL_UNIQUE,
    reason="the database does not enforce conditional unique constraints (no partial indexes)",
)
