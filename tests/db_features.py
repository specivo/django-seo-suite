"""Database helpers for tests that move migrations back and forth.

The suite runs on SQLite, PostgreSQL, MySQL and MariaDB (tests/settings_test.py).
Every uniqueness rule of the package is a plain unique constraint, enforced on all
four. Only the migration tests need to step back to the 0.4.0 schema, whose
all-sites constraints were conditional (partial indexes, never created on MySQL
and MariaDB: system check models.W036).
"""

from django.db import connection
from django.db.migrations.executor import MigrationExecutor


def migrate(*targets):
    """Migrate to ``targets`` (``(app_label, name)`` pairs) and return that state's apps."""
    executor = MigrationExecutor(connection)
    executor.migrate(list(targets))
    executor.loader.build_graph()
    return executor.loader.project_state(list(targets)).apps


def migrate_to_latest():
    executor = MigrationExecutor(connection)
    executor.migrate(executor.loader.graph.leaf_nodes())


def drop_partial_unique(name):
    """Drop a 0.4.0 conditional unique constraint, so a test can create the duplicates
    an installation on MySQL or MariaDB may hold. Those never created it."""
    if not connection.features.supports_partial_indexes:
        return
    with connection.cursor() as cursor:
        cursor.execute(f"DROP INDEX {connection.ops.quote_name(name)}")


def restore_partial_unique(model, name):
    """Add back what :func:`drop_partial_unique` dropped (``model`` from the same state)."""
    if not connection.features.supports_partial_indexes:
        return
    constraint = next(c for c in model._meta.constraints if c.name == name)
    with connection.schema_editor() as editor:
        editor.add_constraint(model, constraint)
