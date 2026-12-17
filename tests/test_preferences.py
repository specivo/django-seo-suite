"""Admin preferences: registry, effective values, caching, failure isolation, audit, admin page, checks."""

import json
import logging

import pytest
from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.db import DatabaseError, connection, transaction
from django.test.utils import CaptureQueriesContext, override_settings

from seo_suite import preferences
from seo_suite.models import Preference
from seo_suite.preferences import PreferenceDefinition, preference_registry, store
from seo_suite.preferences.checks import check_locked_preferences, check_preference_defaults

pytestmark = pytest.mark.django_db

PAGE = "/admin/seo_suite/preference/"


def _site_switch(**overrides):
    """A per-site bool preference, as the change-history switches will be (settings default False)."""
    fields = {
        "key": "TEST_SWITCH",
        "kind": "bool",
        "default": False,
        "label": "Test switch",
        "section": "Tests",
        "per_site": True,
    }
    return preferences.register(PreferenceDefinition(**{**fields, **overrides}), replace=True)


@pytest.fixture
def switch():
    return _site_switch()


@pytest.fixture
def commit(django_capture_on_commit_callbacks):
    def run(fn, *args, **kwargs):
        with django_capture_on_commit_callbacks(execute=True):
            return fn(*args, **kwargs)

    return run


def _staff(*codenames, superuser=False):
    user = get_user_model().objects.create_user(
        f"staff{get_user_model().objects.count()}", "s@example.com", "pw", is_staff=True, is_superuser=superuser
    )
    for codename in codenames:
        app_label, name = codename.split(".")
        user.user_permissions.add(Permission.objects.get(content_type__app_label=app_label, codename=name))
    return user


# -- registry and validation ---------------------------------------------------------------------------
class TestDefinitions:
    def test_builtins_registered(self):
        assert {
            "INDEXNOW_BATCH_SIZE",
            "INDEXNOW_REQUEST_PAUSE",
            "INDEXNOW_MAX_REQUESTS",
            "NEWS_TITLE_SOURCE",
            "NEWS_TITLE_FIELD",
        } <= set(preference_registry.keys())

    @pytest.mark.parametrize("key", ["lower", "1ABC", "A-B", "", "A" * 65])
    def test_bad_keys_refused(self, key):
        with pytest.raises(ValueError):
            PreferenceDefinition(key=key, kind="int", default=1)

    def test_bad_kind_and_choice_without_choices(self):
        with pytest.raises(ValueError):
            PreferenceDefinition(key="X", kind="json", default=1)
        with pytest.raises(ValueError):
            PreferenceDefinition(key="X", kind="choice", default="a")

    def test_duplicate_key_refused_unless_replace(self, switch):
        with pytest.raises(ValueError):
            preferences.register(PreferenceDefinition(key="TEST_SWITCH", kind="int", default=1))
        assert preferences.register(switch) is switch  # the same definition again is harmless

    @pytest.mark.parametrize(
        ("kind", "extra", "good", "bad"),
        [
            ("int", {"min_value": 1, "max_value": 10}, [1, 10], [0, 11, True, 1.5, "3", None]),
            ("float", {"min_value": 0, "max_value": 60}, [0, 0.5, 60], [-1, 61, float("nan"), float("inf"), False]),
            ("bool", {}, [True, False], [0, 1, "true", None]),
            ("choice", {"choices": (("a", "A"), ("b", "B"))}, ["a", "b"], ["c", None, True]),
            ("text", {"max_length": 5, "pattern": r"[a-z]+"}, ["", "abc"], ["ABC", "abcdef", 3, "a\x00"]),
        ],
    )
    def test_kinds_validate(self, kind, extra, good, bad):
        definition = PreferenceDefinition(key="X", kind=kind, default=good[0], **extra)
        for value in good:
            assert definition.validate(value) == value
        for value in bad:
            with pytest.raises(ValidationError):
                definition.validate(value)

    def test_extra_validators_run(self):
        def even(value):
            if value % 2:
                raise ValidationError("odd")

        definition = PreferenceDefinition(key="X", kind="int", default=2, validators=(even,))
        assert definition.validate(4) == 4
        with pytest.raises(ValidationError):
            definition.validate(3)

    def test_unknown_key_raises(self):
        with pytest.raises(KeyError):
            preferences.get("NOT_REGISTERED")


# -- effective values ----------------------------------------------------------------------------------
class TestValues:
    def test_install_changes_nothing_every_key_is_the_settings_value(self):
        """Item 19: with no saved row, every registered preference equals its settings value."""
        assert Preference.objects.count() == 0
        for definition in preference_registry.all():
            value, source = preferences.lookup(definition.key)
            assert (value, source) == (definition.settings_value(), "settings")

    def test_settings_value_follows_settings(self, settings):
        settings.SEO_SUITE = {**settings.SEO_SUITE, "INDEXNOW": {"BATCH_SIZE": 500}, "NEWS_TITLE_SOURCE": "str"}
        assert preferences.get("INDEXNOW_BATCH_SIZE") == 500
        assert preferences.get("NEWS_TITLE_SOURCE") == "str"

    def test_saved_value_wins_over_settings(self, commit):
        commit(preferences.set_value, "INDEXNOW_BATCH_SIZE", 250)
        assert preferences.lookup("INDEXNOW_BATCH_SIZE") == (250, "saved")
        commit(preferences.clear_value, "INDEXNOW_BATCH_SIZE")
        assert preferences.lookup("INDEXNOW_BATCH_SIZE") == (10_000, "settings")

    def test_site_row_wins_for_its_site_only(self, switch, commit):
        commit(preferences.set_value, "TEST_SWITCH", True, site_id=2)
        assert preferences.lookup("TEST_SWITCH", site_id=2) == (True, "saved_site")
        assert preferences.lookup("TEST_SWITCH", site_id=3) == (False, "settings")
        assert preferences.get("TEST_SWITCH") is False
        commit(preferences.set_value, "TEST_SWITCH", True)
        assert preferences.lookup("TEST_SWITCH", site_id=3) == (True, "saved")
        commit(preferences.set_value, "TEST_SWITCH", False, site_id=3)
        assert preferences.lookup("TEST_SWITCH", site_id=3) == (False, "saved_site")

    def test_site_rows_refused_for_global_preferences(self):
        with pytest.raises(ValueError):
            preferences.set_value("INDEXNOW_BATCH_SIZE", 5, site_id=2)
        with pytest.raises(ValueError):
            _site_switch()
            preferences.set_value("TEST_SWITCH", True, site_id=0)

    def test_site_id_of_a_global_preference_is_ignored(self, commit):
        commit(preferences.set_value, "INDEXNOW_BATCH_SIZE", 7)
        assert preferences.get("INDEXNOW_BATCH_SIZE", site_id=4) == 7

    def test_locked_key_uses_settings_and_refuses_writes(self, settings, commit):
        commit(preferences.set_value, "INDEXNOW_BATCH_SIZE", 250)
        settings.SEO_SUITE = {**settings.SEO_SUITE, "LOCKED_PREFERENCES": ["INDEXNOW_BATCH_SIZE"]}
        assert preferences.lookup("INDEXNOW_BATCH_SIZE") == (10_000, "locked")
        assert preferences.is_locked("INDEXNOW_BATCH_SIZE") and not preferences.is_locked("NEWS_TITLE_SOURCE")
        with pytest.raises(PermissionError):
            preferences.set_value("INDEXNOW_BATCH_SIZE", 300)
        with pytest.raises(PermissionError):
            preferences.clear_value("INDEXNOW_BATCH_SIZE")
        assert json.loads(Preference.objects.get().value) == 250  # kept, ignored while locked

    def test_star_locks_everything(self, settings):
        settings.SEO_SUITE = {**settings.SEO_SUITE, "LOCKED_PREFERENCES": ["*"]}
        assert all(preferences.is_locked(key) for key in preference_registry.keys())

    @pytest.mark.parametrize("raw", ["oops", 5, [1, 2]])
    def test_malformed_lock_setting_locks_nothing(self, settings, raw):
        settings.SEO_SUITE = {**settings.SEO_SUITE, "LOCKED_PREFERENCES": raw}
        assert not preferences.is_locked("INDEXNOW_BATCH_SIZE")

    def test_invalid_values_refused_on_write(self):
        with pytest.raises(ValidationError):
            preferences.set_value("INDEXNOW_BATCH_SIZE", 10_001)
        with pytest.raises(ValidationError):
            preferences.set_value("NEWS_TITLE_SOURCE", "nonsense")
        assert Preference.objects.count() == 0

    @pytest.mark.parametrize("raw", ["not json", '"a string"', "20000", "null", '{"a": 1}'])
    def test_bad_stored_value_falls_back_and_is_logged_once(self, raw, caplog):
        Preference.objects.create(key="INDEXNOW_BATCH_SIZE", value=raw)
        store.reset()
        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            assert preferences.lookup("INDEXNOW_BATCH_SIZE") == (10_000, "settings")
            assert preferences.get("INDEXNOW_BATCH_SIZE") == 10_000
        assert sum("not valid" in record.getMessage() for record in caplog.records) == 1

    def test_row_of_an_unregistered_key_is_ignored(self):
        Preference.objects.create(key="GONE", value="1")
        store.reset()
        assert preferences.get("INDEXNOW_BATCH_SIZE") == 10_000

    def test_write_stores_compact_json_and_user(self, commit):
        user = _staff()
        user.username = "u" * 150
        row, old, created = commit(preferences.set_value, "NEWS_TITLE_SOURCE", "full_title", user=user)
        assert (row.value, row.updated_by, old, created) == ('"full_title"', "u" * 150, None, True)
        row, old, created = commit(preferences.set_value, "NEWS_TITLE_SOURCE", "str")
        assert (old, created, Preference.objects.count()) == ("full_title", False, 1)

    def test_concurrent_first_write_updates_the_winner(self, monkeypatch):
        """The insert loses to a row created in between: the row is updated, no IntegrityError."""
        real_first = Preference.objects.none().__class__.first
        calls = []

        def first(queryset):
            if not calls:
                calls.append(1)
                Preference.objects.create(key="INDEXNOW_BATCH_SIZE", value="5")  # the other writer
                return None
            return real_first(queryset)

        monkeypatch.setattr(type(Preference.objects.all()), "first", first)
        row, old, created = preferences.set_value("INDEXNOW_BATCH_SIZE", 6)
        assert (created, old, json.loads(Preference.objects.get().value)) == (False, 5, 6)


# -- audit ----------------------------------------------------------------------------------------------
class TestAudit:
    def test_signal_and_log_on_set_and_clear(self, commit, caplog):
        seen = []

        def receiver(sender, **kwargs):
            seen.append((kwargs["key"], kwargs["site_id"], kwargs["old"], kwargs["new"], kwargs["cleared"]))

        preferences.preference_changed.connect(receiver)
        try:
            with caplog.at_level(logging.INFO, logger="seo_suite"):
                commit(preferences.set_value, "INDEXNOW_REQUEST_PAUSE", 2.5)
                commit(preferences.set_value, "INDEXNOW_REQUEST_PAUSE", 3)
                commit(preferences.clear_value, "INDEXNOW_REQUEST_PAUSE")
        finally:
            preferences.preference_changed.disconnect(receiver)
        assert seen == [
            ("INDEXNOW_REQUEST_PAUSE", None, None, 2.5, False),
            ("INDEXNOW_REQUEST_PAUSE", None, 2.5, 3.0, False),
            ("INDEXNOW_REQUEST_PAUSE", None, 3.0, None, True),
        ]
        lines = [r.getMessage() for r in caplog.records if "preference INDEXNOW_REQUEST_PAUSE" in r.getMessage()]
        assert len(lines) == 3 and "(settings value)" in lines[-1]

    def test_rolled_back_change_is_never_announced(self, django_capture_on_commit_callbacks, caplog):
        """Security review: the log line and the signal wait for the commit."""
        seen = []

        def receiver(sender, **kwargs):
            seen.append(kwargs["key"])

        preferences.preference_changed.connect(receiver)
        try:
            with caplog.at_level(logging.INFO, logger="seo_suite"):
                with django_capture_on_commit_callbacks(execute=True), pytest.raises(RuntimeError):
                    with transaction.atomic():
                        preferences.set_value("INDEXNOW_MAX_REQUESTS", 3)
                        raise RuntimeError("a later step failed")
        finally:
            preferences.preference_changed.disconnect(receiver)
        assert seen == [] and "preference INDEXNOW_MAX_REQUESTS" not in caplog.text

    def test_undecodable_row_is_logged_quoted(self):
        """Security review: a tampered row cannot put a line break into a log line."""
        assert store.short(store.Undecodable("x\nFAKE LINE")) == repr("x\nFAKE LINE")
        assert isinstance(store.decode("[" * 100_000), store.Undecodable)  # nesting too deep

    def test_broken_receiver_does_not_undo_the_save(self, commit, caplog):
        def broken(sender, **kwargs):
            raise RuntimeError("receiver bug")

        preferences.preference_changed.connect(broken)
        try:
            commit(preferences.set_value, "INDEXNOW_MAX_REQUESTS", 3)
        finally:
            preferences.preference_changed.disconnect(broken)
        assert preferences.get("INDEXNOW_MAX_REQUESTS") == 3
        assert "receiver failed" in caplog.text


# -- caching -------------------------------------------------------------------------------------------
class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    fake = _Clock()
    monkeypatch.setattr(store.time, "monotonic", fake)
    return fake


class TestCaching:
    def test_own_uncommitted_write_is_read_from_the_table(self):
        """Inside the writing transaction every read goes to the table (never to a cache)."""
        preferences.set_value("INDEXNOW_BATCH_SIZE", 300)
        with CaptureQueriesContext(connection) as queries:
            assert preferences.get("INDEXNOW_BATCH_SIZE") == 300
        assert any("seo_suite_preference" in q["sql"] for q in queries)

    def test_cold_read_is_one_select_of_the_table(self):
        with CaptureQueriesContext(connection) as queries:
            preferences.get("INDEXNOW_BATCH_SIZE")
        selects = [q["sql"] for q in queries if q["sql"].lstrip().upper().startswith("SELECT")]
        assert len(selects) == 1 and "seo_suite_preference" in selects[0]
        assert len(queries) <= 3  # inside the test's transaction: savepoint, select, release

    def test_shared_snapshot_serves_a_new_process_without_query(self, clock):
        preferences.get("INDEXNOW_BATCH_SIZE")  # fills the cache
        store.reset()  # a second process: empty memo, same (shared) cache
        with CaptureQueriesContext(connection) as queries:
            preferences.get("INDEXNOW_BATCH_SIZE")
        assert len(queries) == 0

    def test_memo_expires_after_local_seconds(self, clock):
        preferences.get("INDEXNOW_BATCH_SIZE")
        # Another process saved a value and bumped the generation (simulated without our receivers).
        Preference.objects.bulk_create([Preference(key="INDEXNOW_BATCH_SIZE", value="42")])
        from seo_suite import cache as seo_cache

        seo_cache._bump_counter(store._generation_key())
        clock.now += store.LOCAL_SECONDS - 1
        assert preferences.get("INDEXNOW_BATCH_SIZE") == 10_000  # memo still fresh
        clock.now += 2
        assert preferences.get("INDEXNOW_BATCH_SIZE") == 42

    def test_save_is_seen_at_once_in_this_process(self, commit):
        assert preferences.get("INDEXNOW_BATCH_SIZE") == 10_000
        commit(preferences.set_value, "INDEXNOW_BATCH_SIZE", 77)
        assert preferences.get("INDEXNOW_BATCH_SIZE") == 77

    def test_commit_bumps_the_generation(self, commit):
        from seo_suite import cache as seo_cache

        before = seo_cache._read_counter(store._generation_key())
        commit(preferences.set_value, "INDEXNOW_BATCH_SIZE", 77)
        assert seo_cache._read_counter(store._generation_key()) > before

    def test_uncommitted_value_never_cached(self):
        """A value written in a transaction that rolls back never reaches the memo or the shared cache."""
        assert preferences.get("INDEXNOW_BATCH_SIZE") == 10_000
        with pytest.raises(RuntimeError):
            with transaction.atomic():
                preferences.set_value("INDEXNOW_BATCH_SIZE", 55)
                assert preferences.get("INDEXNOW_BATCH_SIZE") == 55  # own transaction sees it
                raise RuntimeError("rollback")
        assert Preference.objects.count() == 0
        assert preferences.get("INDEXNOW_BATCH_SIZE") == 10_000
        store.reset()
        assert preferences.get("INDEXNOW_BATCH_SIZE") == 10_000

    def test_setting_change_drops_the_memo(self, settings):
        assert preferences.get("INDEXNOW_BATCH_SIZE") == 10_000
        settings.SEO_SUITE = {**settings.SEO_SUITE, "INDEXNOW": {"BATCH_SIZE": 9}}
        assert preferences.get("INDEXNOW_BATCH_SIZE") == 9


@pytest.mark.django_db(transaction=True)
class TestCachingCommitted:
    def test_steady_state_costs_no_query(self):
        preferences.set_value("INDEXNOW_BATCH_SIZE", 300)  # autocommit
        preferences.get("INDEXNOW_BATCH_SIZE")  # warm
        with CaptureQueriesContext(connection) as queries:
            for _ in range(1000):
                assert preferences.get("INDEXNOW_BATCH_SIZE") == 300
                preferences.get("NEWS_TITLE_SOURCE")
        assert len(queries) == 0

    def test_committed_change_reaches_another_process_within_the_memo_time(self, clock):
        assert preferences.get("INDEXNOW_BATCH_SIZE") == 10_000
        other_memo = store._memo  # what another process holds
        preferences.set_value("INDEXNOW_BATCH_SIZE", 11)  # autocommit: bumped at once
        store._memo = other_memo
        assert preferences.get("INDEXNOW_BATCH_SIZE") == 10_000  # until its memo expires
        clock.now += store.LOCAL_SECONDS + 0.1
        assert preferences.get("INDEXNOW_BATCH_SIZE") == 11

    def test_flag_ends_with_the_writing_transaction(self):
        """Code review: after a committed write, reads in a later transaction use the caches again."""
        with transaction.atomic():
            preferences.set_value("INDEXNOW_BATCH_SIZE", 300)
        with transaction.atomic():
            preferences.get("INDEXNOW_BATCH_SIZE")  # one cold read
            with CaptureQueriesContext(connection) as queries:
                for _ in range(5):
                    assert preferences.get("INDEXNOW_BATCH_SIZE") == 300
        assert len(queries) == 0

    def test_flag_ends_with_a_rolled_back_transaction(self):
        with pytest.raises(RuntimeError), transaction.atomic():
            preferences.set_value("INDEXNOW_BATCH_SIZE", 300)
            raise RuntimeError
        with transaction.atomic():
            assert preferences.get("INDEXNOW_BATCH_SIZE") == 10_000
            with CaptureQueriesContext(connection) as queries:
                preferences.get("INDEXNOW_BATCH_SIZE")
        assert len(queries) == 0

    def test_load_overtaken_by_a_change_does_not_fill_the_memo(self, monkeypatch):
        """Code review: a snapshot read before a commit must not be kept for LOCAL_SECONDS after it."""
        real_load = store._load

        def load_then_change():
            values = real_load()
            store._invalidate()  # another thread's commit lands while this load runs
            return values

        monkeypatch.setattr(store, "_load", load_then_change)
        preferences.get("INDEXNOW_BATCH_SIZE")
        assert store._memo is None

    def test_autocommit_cold_read_is_exactly_one_query(self):
        with CaptureQueriesContext(connection) as queries:
            preferences.get("INDEXNOW_BATCH_SIZE")
        assert len(queries) == 1


# -- failure isolation ---------------------------------------------------------------------------------
BROKEN_CACHE = {
    "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
    "broken": {"BACKEND": "tests.test_cache_outage.BrokenCache"},
}


class TestFailures:
    def test_cache_down_reads_the_table(self, settings, commit):
        commit(preferences.set_value, "INDEXNOW_BATCH_SIZE", 12)
        with override_settings(CACHES=BROKEN_CACHE, SEO_SUITE={**settings.SEO_SUITE, "CACHE_BACKEND": "broken"}):
            assert preferences.get("INDEXNOW_BATCH_SIZE") == 12

    def test_cache_down_write_still_saves(self, settings, caplog):
        with override_settings(CACHES=BROKEN_CACHE, SEO_SUITE={**settings.SEO_SUITE, "CACHE_BACKEND": "broken"}):
            with transaction.atomic():
                preferences.set_value("INDEXNOW_BATCH_SIZE", 13)
        assert json.loads(Preference.objects.get().value) == 13

    def _refuse_preference_reads(self):
        def refuse(execute, sql, params, many, context):
            if "seo_suite_preference" in sql:
                raise DatabaseError("database is down")
            return execute(sql, params, many, context)

        return connection.execute_wrapper(refuse)

    def test_database_error_gives_settings_values_logged_once(self, clock, caplog):
        with self._refuse_preference_reads(), caplog.at_level(logging.WARNING, logger="seo_suite"):
            for _ in range(3):
                assert preferences.get("INDEXNOW_BATCH_SIZE") == 10_000
                clock.now += store.LOCAL_SECONDS + 1  # each read retries the database
        assert sum("could not read the saved preferences" in r.getMessage() for r in caplog.records) == 1

    def test_failure_memoised_for_local_seconds(self, clock):
        with self._refuse_preference_reads():
            preferences.get("INDEXNOW_BATCH_SIZE")
            with CaptureQueriesContext(connection) as queries:
                preferences.get("INDEXNOW_BATCH_SIZE")
        assert len(queries) == 0

    def test_database_error_does_not_break_the_surrounding_transaction(self):
        with transaction.atomic():
            with self._refuse_preference_reads():
                assert preferences.get("INDEXNOW_BATCH_SIZE") == 10_000
            assert get_user_model().objects.count() == 0  # the transaction still works

    def test_logged_again_after_a_good_read(self, clock, caplog):
        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            with self._refuse_preference_reads():
                preferences.get("INDEXNOW_BATCH_SIZE")
            clock.now += store.LOCAL_SECONDS + 1
            preferences.get("INDEXNOW_BATCH_SIZE")
            clock.now += store.LOCAL_SECONDS + 1
            with self._refuse_preference_reads():
                from django.core.cache import cache

                cache.clear()
                preferences.get("INDEXNOW_BATCH_SIZE")
        assert sum("could not read the saved preferences" in r.getMessage() for r in caplog.records) == 2

    def test_before_apps_ready_no_query(self, monkeypatch):
        monkeypatch.setattr(store.apps, "ready", False)
        with CaptureQueriesContext(connection) as queries:
            assert preferences.get("INDEXNOW_BATCH_SIZE") == 10_000
        assert len(queries) == 0


# -- admin page ----------------------------------------------------------------------------------------
class TestAdmin:
    def _post(self, client, data, url=PAGE):
        return client.post(url, data, follow=True)

    def _form(self, client, url=PAGE):
        """The page's current values as POST data (as a browser would send them)."""
        form = client.get(url).context["form"]
        data = {}
        for name, field in form.fields.items():
            if field.disabled:
                continue
            value = form[name].value()
            if isinstance(value, bool):
                if value:
                    data[name] = "on"
            elif value is not None:
                data[name] = str(value)
            if field.show_hidden_initial and value is not None:
                data[f"initial-{name}"] = ("True" if value else "False") if isinstance(value, bool) else str(value)
        return data

    def test_page_lists_every_preference(self, admin_client):
        response = admin_client.get(PAGE)
        assert response.status_code == 200
        body = response.content.decode()
        for key in preference_registry.keys():
            assert key in body
        assert "SEO Suite preferences" in body

    def test_stale_form_never_undoes_another_save(self, admin_client):
        """Code review: a field the user left alone is not saved, even if the table changed meanwhile."""
        data = self._form(admin_client)  # shows the settings values
        preferences.set_value("INDEXNOW_REQUEST_PAUSE", 5)  # another admin, another tab
        data["INDEXNOW_MAX_REQUESTS"] = "7"  # this admin changes only this one
        self._post(admin_client, data)
        assert preferences.get("INDEXNOW_REQUEST_PAUSE") == 5.0
        assert preferences.get("INDEXNOW_MAX_REQUESTS") == 7

    def test_page_reads_the_table_not_a_stale_snapshot(self, admin_client, clock):
        preferences.get("INDEXNOW_BATCH_SIZE")  # memo: the settings value
        stale = store._memo
        preferences.set_value("INDEXNOW_BATCH_SIZE", 77)
        store._memo = stale  # this process has not seen the change yet
        form = admin_client.get(PAGE).context["form"]
        assert form["INDEXNOW_BATCH_SIZE"].value() == 77
        assert store._memo is stale  # the page read neither filled nor dropped the memo

    def test_save_unchanged_form_creates_no_row(self, admin_client):
        response = self._post(admin_client, self._form(admin_client))
        assert "No preference changed" in response.content.decode()
        assert Preference.objects.count() == 0

    def test_change_is_saved_and_logged(self, admin_client, django_capture_on_commit_callbacks):
        data = {**self._form(admin_client), "INDEXNOW_BATCH_SIZE": "500"}
        with django_capture_on_commit_callbacks(execute=True):
            response = self._post(admin_client, data)
        assert "1 preference(s) saved" in response.content.decode()
        assert preferences.lookup("INDEXNOW_BATCH_SIZE") == (500, "saved")
        row = Preference.objects.get()
        assert row.updated_by == "admin"
        entry = LogEntry.objects.get(object_id=str(row.pk))
        assert entry.is_addition() and entry.get_change_message() == (
            "INDEXNOW_BATCH_SIZE (all sites): (settings value) -> 500"
        )
        data = {**self._form(admin_client), "INDEXNOW_BATCH_SIZE": "600"}
        self._post(admin_client, data)
        latest = LogEntry.objects.order_by("-pk").first()
        assert latest.is_change() and latest.get_change_message() == "INDEXNOW_BATCH_SIZE (all sites): 500 -> 600"

    def test_reset_box_goes_back_to_settings(self, admin_client):
        preferences.set_value("NEWS_TITLE_SOURCE", "str")
        data = {**self._form(admin_client), "reset__NEWS_TITLE_SOURCE": "on"}
        self._post(admin_client, data)
        assert Preference.objects.count() == 0
        latest = LogEntry.objects.order_by("-pk").first()
        assert latest.get_change_message() == 'NEWS_TITLE_SOURCE (all sites): "str" -> (settings value)'

    def test_invalid_value_is_a_form_error(self, admin_client):
        data = {**self._form(admin_client), "INDEXNOW_BATCH_SIZE": "10001", "NEWS_TITLE_FIELD": "bad field!"}
        response = admin_client.post(PAGE, data)
        assert response.status_code == 200
        assert set(response.context["form"].errors) == {"INDEXNOW_BATCH_SIZE", "NEWS_TITLE_FIELD"}
        assert Preference.objects.count() == 0

    def test_locked_key_is_read_only_with_reason(self, admin_client, settings):
        settings.SEO_SUITE = {**settings.SEO_SUITE, "LOCKED_PREFERENCES": ["INDEXNOW_BATCH_SIZE"]}
        response = admin_client.get(PAGE)
        assert response.context["form"].fields["INDEXNOW_BATCH_SIZE"].disabled
        assert "LOCKED_PREFERENCES" in response.content.decode()
        data = {**self._form(admin_client), "INDEXNOW_BATCH_SIZE": "5"}  # a crafted POST
        self._post(admin_client, data)
        assert Preference.objects.count() == 0

    def test_staff_without_permission_is_refused(self, client):
        client.force_login(_staff())
        assert client.get(PAGE).status_code == 403
        assert client.post(PAGE, {"INDEXNOW_BATCH_SIZE": "5"}).status_code == 403

    def test_view_permission_reads_but_cannot_save(self, client):
        client.force_login(_staff("seo_suite.view_preference"))
        response = client.get(PAGE)
        assert response.status_code == 200 and not response.context["can_save"]
        assert all(field.disabled for field in response.context["form"].fields.values())
        assert client.post(PAGE, {"INDEXNOW_BATCH_SIZE": "5"}).status_code == 403
        assert Preference.objects.count() == 0

    def test_change_permission_saves(self, client):
        client.force_login(_staff("seo_suite.change_preference"))
        data = {**self._form(client), "INDEXNOW_MAX_REQUESTS": "4"}
        self._post(client, data)
        assert preferences.get("INDEXNOW_MAX_REQUESTS") == 4

    def test_extra_permission_per_key(self, client):
        _site_switch(permission="seo_suite.delete_robotstxt")
        client.force_login(_staff("seo_suite.change_preference"))
        assert client.get(PAGE).context["form"].fields["TEST_SWITCH"].disabled
        data = {**self._form(client), "TEST_SWITCH": "on"}
        self._post(client, data)
        assert preferences.get("TEST_SWITCH") is False
        client.force_login(_staff("seo_suite.change_preference", "seo_suite.delete_robotstxt"))
        self._post(client, {**self._form(client), "TEST_SWITCH": "on"})
        assert preferences.get("TEST_SWITCH") is True

    def test_non_staff_goes_to_login(self, client):
        user = get_user_model().objects.create_user("plain", "p@example.com", "pw")
        client.force_login(user)
        response = client.get(PAGE)
        assert response.status_code == 302 and "login" in response["Location"]

    def test_no_add_or_delete_views(self, admin_client):
        assert admin_client.get(PAGE + "add/").status_code == 403
        row, _old, _created = preferences.set_value("INDEXNOW_MAX_REQUESTS", 2)
        assert admin_client.get(f"{PAGE}{row.pk}/delete/").status_code == 403
        assert admin_client.get(f"{PAGE}{row.pk}/change/").status_code == 302

    def test_site_scope_lists_per_site_preferences_only(self, admin_client, switch):
        response = admin_client.get(PAGE + "?site=2")
        assert list(response.context["form"].fields) == ["TEST_SWITCH"]
        self._post(admin_client, {"TEST_SWITCH": "on"}, url=PAGE + "?site=2")
        assert preferences.lookup("TEST_SWITCH", site_id=2) == (True, "saved_site")
        assert preferences.get("TEST_SWITCH") is False
        assert any(scope == 2 for scope, _name in admin_client.get(PAGE).context["scopes"])

    def test_site_scope_ignored_without_per_site_preferences(self, admin_client):
        response = admin_client.get(PAGE + "?site=2")
        assert response.context["site_id"] is None and response.context["scopes"] == []

    @pytest.mark.parametrize("raw", ["x", "0", "-1", "99999999999"])
    def test_bad_site_parameter_means_all_sites(self, admin_client, switch, raw):
        assert admin_client.get(PAGE + f"?site={raw}").context["site_id"] is None

    def test_values_are_escaped(self, admin_client):
        preferences.register(PreferenceDefinition(key="TEST_TEXT", kind="text", default="<b>settings</b>"))
        preferences.set_value("TEST_TEXT", "<script>alert(1)</script>")
        body = admin_client.get(PAGE).content.decode()
        assert "<script>alert(1)" not in body and "<b>settings" not in body
        assert "&lt;script&gt;alert(1)" in body

    def test_database_error_on_save_is_a_message(self, admin_client, monkeypatch):
        def fail(*args, **kwargs):
            raise DatabaseError("deadlock")

        monkeypatch.setattr(store, "set_value", fail)
        data = {**self._form(admin_client), "INDEXNOW_BATCH_SIZE": "5"}
        response = self._post(admin_client, data)
        assert "Not saved" in response.content.decode()


# -- system checks -------------------------------------------------------------------------------------
class TestChecks:
    def test_defaults_pass(self):
        assert check_preference_defaults() == [] and check_locked_preferences() == []

    def test_e018_invalid_settings_value(self, settings):
        settings.SEO_SUITE = {**settings.SEO_SUITE, "NEWS_TITLE_SOURCE": "headline"}
        assert [m.id for m in check_preference_defaults()] == ["seo_suite.E018"]

    def test_w018_settings_name_an_unlisted_news_title_field(self, settings):
        """Security review: a field not in news_title_fields is a warning, and is ignored at runtime."""
        import gc

        gc.collect()  # sitemap classes made by earlier tests
        settings.SEO_SUITE = {**settings.SEO_SUITE, "NEWS_TITLE_FIELD": "internal_notes"}
        messages = check_preference_defaults()
        assert [m.id for m in messages] == ["seo_suite.W018"] and "internal_notes" in messages[0].msg

    def test_w018_not_raised_for_a_listed_field(self, settings, monkeypatch):
        from seo_suite.sitemaps import NewsSitemap

        monkeypatch.setattr(NewsSitemap, "news_title_fields", ("headline",))
        settings.SEO_SUITE = {**settings.SEO_SUITE, "NEWS_TITLE_FIELD": "headline"}
        assert check_preference_defaults() == []

    def test_e018_raising_default(self):
        def broken():
            raise RuntimeError("bug")

        preferences.register(PreferenceDefinition(key="BROKEN", kind="int", default=broken))
        assert [m.id for m in check_preference_defaults()] == ["seo_suite.E018"]

    @pytest.mark.parametrize("raw", ["INDEXNOW_BATCH_SIZE", 5, ["INDEXNOW_BATCH_SIZE", 3]])
    def test_e019_malformed_lock_list(self, settings, raw):
        settings.SEO_SUITE = {**settings.SEO_SUITE, "LOCKED_PREFERENCES": raw}
        assert [m.id for m in check_locked_preferences()] == ["seo_suite.E019"]

    def test_w019_unknown_key(self, settings):
        settings.SEO_SUITE = {**settings.SEO_SUITE, "LOCKED_PREFERENCES": ["*", "INDEXNOW_BATCH_SIZE", "TYPO"]}
        messages = check_locked_preferences()
        assert [m.id for m in messages] == ["seo_suite.W019"] and "TYPO" in messages[0].msg


# -- request cost --------------------------------------------------------------------------------------
class TestRequestCost:
    @pytest.fixture
    def reads(self, monkeypatch):
        calls = []
        real = store._values

        def counting():
            calls.append(1)
            return real()

        monkeypatch.setattr(store, "_values", counting)
        return calls

    def test_normal_page_404_and_robots_read_no_preference(self, client, reads):
        assert client.get("/en/about/").status_code == 200
        assert client.get("/no-such-page/").status_code == 404
        assert client.get("/robots.txt").status_code == 200
        assert reads == []

    def test_news_sitemap_request_costs_no_extra_query_when_warm(self, client, settings):
        import datetime

        from django.test.utils import CaptureQueriesContext
        from django.utils import timezone

        from tests.test_preferences_features import _news
        from tests.testapp.models import NewsArticle

        NewsArticle.objects.create(title="A", slug="a", published_at=timezone.now() - datetime.timedelta(hours=1))
        settings.SEO_SUITE = {**settings.SEO_SUITE, "SITEMAPS": {"news": type(_news())}}
        client.get("/sitemap-news.xml")  # warm (sites, preferences)
        with CaptureQueriesContext(connection) as warm:
            first = client.get("/sitemap-news.xml")
        store.reset()
        from django.core.cache import cache

        cache.clear()
        with CaptureQueriesContext(connection) as cold:
            second = client.get("/sitemap-news.xml")
        assert first.status_code == second.status_code == 200 and first.content == second.content
        assert b"<news:title>A</news:title>" in first.content
        selects = [q for q in cold if "seo_suite_preference" in q["sql"]]
        assert len(selects) == 1 and not any("seo_suite_preference" in q["sql"] for q in warm)
