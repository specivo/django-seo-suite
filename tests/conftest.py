import pytest
from django.db.backends.signals import connection_created
from django.dispatch import receiver


@receiver(connection_created, dispatch_uid="seo_suite_tests_sqlite_journal_mode")
def _set_sqlite_journal_mode(sender, connection, **kwargs):
    """Apply ``?journal_mode=`` of a file-based SQLite test URL (see tests/settings_test.py).

    The pragma is set per connection because Django 4.2 has no SQLite
    ``init_command``. WAL is a property of the file, so setting it again on
    each connection is harmless.
    """
    if connection.vendor != "sqlite":
        return
    journal_mode = connection.settings_dict.get("TEST", {}).get("JOURNAL_MODE")
    if journal_mode:
        with connection.cursor() as cursor:
            cursor.execute(f"PRAGMA journal_mode={journal_mode}")


@pytest.fixture(autouse=True)
def _isolate_registries():
    """Isolate per-test registry/cache state without losing startup registrations.

    Snapshot the registries (which already contain any providers registered by
    installed contrib apps' ``ready()``) and restore them afterwards, so a test
    that registers an extra provider/profile doesn't leak into the next test.
    """
    from django.core.cache import cache

    # purging tables that grow
    from seo_suite.maintenance import purge_registry
    from seo_suite.providers.registry import provider_registry, renderer_registry
    from seo_suite.resolver import reset_resolver
    from seo_suite.schema.registry import schema_registry

    saved_purge_targets = dict(purge_registry._targets)
    saved_providers = dict(provider_registry._providers)
    saved_renderers = dict(renderer_registry._renderers)
    saved_profiles = dict(schema_registry._profiles)
    reset_resolver()
    cache.clear()
    yield
    provider_registry._providers.clear()
    provider_registry._providers.update(saved_providers)
    renderer_registry._renderers.clear()
    renderer_registry._renderers.update(saved_renderers)
    schema_registry._profiles.clear()
    schema_registry._profiles.update(saved_profiles)
    purge_registry._targets.clear()
    purge_registry._targets.update(saved_purge_targets)
    reset_resolver()
    cache.clear()
