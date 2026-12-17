"""``seo_suite.cache`` became a package; every name of the old module must still import from it."""

import pytest
from django.test import override_settings

from seo_suite import cache as cache_module
from seo_suite import extension

# Every name the single-module ``seo_suite/cache.py`` defined (0.5.0 before the split).
# Names it only imported (``hashlib``, ``time``, ``caches``, ``get_settings``, ...) are not part of it.
OLD_MODULE_NAMES = """
CACHE_ERROR_LOG_INTERVAL PATH_RULE_MISS REDIRECT_CACHE_FORMAT _DELETE_UID _SAVE_UID _after_commit
_allowed_labels _allowed_memo _allowlist _ancestor_identities _apps_ready _bump_counter _bump_counters
_bump_existing_counter _cache _cached_labels _concrete_label _connect_model _connected_models
_disconnect_model _error_log_lock _generation _generation_key _invalidate_identities _invalidation_identities
_is_cached_model _is_invalidatable _is_migration_state_model _last_seed _lineage_labels _log_cache_error
_model_label _next_error_log _on_class_prepared _on_invalidate_signal _on_model_change _on_object_rule_change
_on_path_rule_change _on_robots_change _on_setting_changed _paths_key _paths_tracked _pk_children
_pk_parent_chain _prefix _read_counter _redirects_key _redirects_local_generation _request_digest
_reset_cache_error_log _robots_gen _robots_gen_key _robots_key_or_none _safe_get _safe_set _seed _seed_lock
_sync_model_receivers _wants_receivers _with_pk_descendants cache_enabled cache_get cache_set
connect_invalidation connect_object_rule_invalidation connect_path_rule_invalidation
connect_robots_invalidation invalidate invalidate_instance invalidate_paths invalidate_redirects
invalidate_robots is_allowlisted logger make_key object_identity path_rule_key path_rule_lookup
paths_generation redirect_lookup redirects_generation robots_body robots_cache_enabled robots_cache_key
safe_redirects_generation
""".split()

EXTENSION_CACHE_NAMES = [
    "connect_object_rule_invalidation",
    "connect_path_rule_invalidation",
    "invalidate",
    "invalidate_instance",
    "invalidate_paths",
    "paths_generation",
]


@pytest.mark.parametrize("name", OLD_MODULE_NAMES)
def test_old_name_still_resolves(name):
    # ``from seo_suite.cache import <name>`` goes through the same attribute lookup.
    assert hasattr(cache_module, name)


@pytest.mark.parametrize("name", EXTENSION_CACHE_NAMES)
def test_extension_reexports_the_same_object(name):
    assert getattr(extension, name) is getattr(cache_module, name)


def test_dir_lists_every_old_name():
    assert set(OLD_MODULE_NAMES) <= set(dir(cache_module))


def test_unknown_name_raises_attribute_error():
    with pytest.raises(AttributeError):
        name = "no_such_name"
        getattr(cache_module, name)


def test_rebound_state_is_read_live():
    from seo_suite.cache import invalidation

    with override_settings(SEO_SUITE={"OBJECT_MODELS": ["testapp.article"]}):
        assert "testapp.article" in cache_module._cached_labels
        assert cache_module._cached_labels is invalidation._cached_labels
        assert cache_module._pk_children is invalidation._pk_children
    assert cache_module._cached_labels is invalidation._cached_labels
