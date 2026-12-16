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
    from seo_suite.preferences import preference_registry
    from seo_suite.preferences import reset as reset_preferences
    from seo_suite.providers.registry import provider_registry, renderer_registry
    from seo_suite.resolver import reset_resolver
    from seo_suite.schema.registry import schema_registry

    saved_purge_targets = dict(purge_registry._targets)
    saved_preferences = dict(preference_registry._definitions)
    saved_providers = dict(provider_registry._providers)
    saved_renderers = dict(renderer_registry._renderers)
    saved_profiles = dict(schema_registry._profiles)
    reset_resolver()
    cache.clear()
    reset_preferences()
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
    reset_preferences()
    preference_registry._definitions.clear()
    preference_registry._definitions.update(saved_preferences)


# --- IndexNow: no test may reach the network ---
_LOOPBACK_NAMES = {"localhost", "localhost.localdomain", "ip6-localhost"}


def _is_loopback(address) -> bool:
    """Whether a ``socket.connect`` address stays on this machine (UNIX sockets included)."""
    import ipaddress

    if not isinstance(address, tuple):
        return True  # AF_UNIX path
    host = str(address[0]).lower().strip("[]")
    if host in _LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


class NetworkAccessInTests(RuntimeError):
    """A test tried to open a connection to another machine: mock the call instead."""


@pytest.fixture(autouse=True)
def _no_network(request, monkeypatch):
    """Refuse every outbound connection that is not to loopback, so a missed mock fails loudly.

    Database servers on loopback (the PostgreSQL/MySQL test containers) stay reachable;
    their drivers connect from C, outside this guard, in any case.
    """
    import socket

    if request.node.get_closest_marker("live_indexnow"):
        return  # the deselected real-endpoint test (pytest -m live_indexnow)
    real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex

    def connect(self, address):
        if not _is_loopback(address):
            raise NetworkAccessInTests(f"network access in tests: {address!r}")
        return real_connect(self, address)

    def connect_ex(self, address):
        if not _is_loopback(address):
            raise NetworkAccessInTests(f"network access in tests: {address!r}")
        return real_connect_ex(self, address)

    real_getaddrinfo = socket.getaddrinfo

    def getaddrinfo(host, *args, **kwargs):
        # No DNS lookup either: a missed mock must not even resolve an endpoint's name.
        name = host.decode() if isinstance(host, bytes) else host
        if name is not None and not _is_loopback((name, 0)):
            raise NetworkAccessInTests(f"DNS lookup in tests: {name!r}")
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
