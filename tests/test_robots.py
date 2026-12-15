"""Versioned robots.txt: model, activation, serving, caching, admin."""

import pytest
from django.test import Client, override_settings

from seo_suite.models import RobotsTxt
from tests.db_features import SUPPORTS_CONDITIONAL_UNIQUE, needs_conditional_unique

pytestmark = pytest.mark.django_db


class TestVersioning:
    def test_version_auto_increments_per_site(self):
        a = RobotsTxt.objects.create(content="a")
        b = RobotsTxt.objects.create(content="b")
        assert (a.version, b.version) == (1, 2)

    def test_versions_independent_across_sites(self):
        g1 = RobotsTxt.objects.create(content="g1")  # site None
        s1 = RobotsTxt.objects.create(content="s1", site_id=5)
        g2 = RobotsTxt.objects.create(content="g2")
        s2 = RobotsTxt.objects.create(content="s2", site_id=5)
        assert (g1.version, g2.version) == (1, 2)
        assert (s1.version, s2.version) == (1, 2)


class TestActivation:
    def test_activate_sets_active_and_timestamp(self):
        r = RobotsTxt.objects.create(content="x")
        assert not r.is_active and r.activated_at is None
        r.activate("alice")
        r.refresh_from_db()
        assert r.is_active
        assert r.activated_at is not None

    def test_activate_deactivates_siblings_same_site(self):
        v1 = RobotsTxt.objects.create(content="1", site_id=1)
        v2 = RobotsTxt.objects.create(content="2", site_id=1)
        v1.activate()
        v2.activate()
        v1.refresh_from_db()
        v2.refresh_from_db()
        assert not v1.is_active and v2.is_active
        # exactly one active for the site
        assert RobotsTxt.objects.filter(site_id=1, is_active=True).count() == 1

    def test_activation_isolated_between_sites(self):
        g = RobotsTxt.objects.create(content="g")
        s = RobotsTxt.objects.create(content="s", site_id=2)
        g.activate()
        s.activate()
        g.refresh_from_db()
        assert g.is_active and s.is_active  # different sites, both stay active


class TestSingleActiveConstraint:
    """The DB guarantees one active version per scope, even bypassing activate()."""

    def test_db_rejects_two_active_for_same_site(self):
        from django.db import IntegrityError, transaction

        RobotsTxt.objects.create(content="a", site_id=1, is_active=True)
        with pytest.raises(IntegrityError), transaction.atomic():
            RobotsTxt.objects.create(content="b", site_id=1, is_active=True)

    def test_db_rejects_two_active_global(self):
        from django.db import IntegrityError, transaction

        RobotsTxt.objects.create(content="a", is_active=True)  # site_id=None
        with pytest.raises(IntegrityError), transaction.atomic():
            RobotsTxt.objects.create(content="b", is_active=True)

    def test_many_inactive_rows_allowed(self):
        for i in range(5):
            RobotsTxt.objects.create(content=str(i), site_id=1)  # is_active=False
        assert RobotsTxt.objects.filter(site_id=1, is_active=False).count() == 5

    def test_active_global_and_active_site_coexist(self):
        RobotsTxt.objects.create(content="g", is_active=True)
        RobotsTxt.objects.create(content="s", site_id=1, is_active=True)
        assert RobotsTxt.objects.filter(is_active=True).count() == 2

    def test_marker_cleared_when_deactivated(self):
        v1 = RobotsTxt.objects.create(content="1", site_id=1)
        v2 = RobotsTxt.objects.create(content="2", site_id=1)
        v1.activate()
        v2.activate()  # must not trip the constraint while swapping
        v1.refresh_from_db()
        assert v1.active_marker is None and v2.active_marker == "site:1"


class TestGetActive:
    def test_site_specific_preferred(self):
        glob = RobotsTxt.objects.create(content="global")
        glob.activate()
        site = RobotsTxt.objects.create(content="site3", site_id=3)
        site.activate()
        assert RobotsTxt.get_active(3).content == "site3"

    def test_falls_back_to_global(self):
        glob = RobotsTxt.objects.create(content="global")
        glob.activate()
        assert RobotsTxt.get_active(99).content == "global"

    def test_none_when_nothing_active(self):
        RobotsTxt.objects.create(content="inactive")
        assert RobotsTxt.get_active(None) is None


class TestRender:
    def test_render_uses_content(self):
        r = RobotsTxt.objects.create(content="User-agent: *\nDisallow: /private")
        assert "Disallow: /private" in r.render()

    def test_render_falls_back_to_setting_when_blank(self):
        r = RobotsTxt.objects.create(content="   ")
        with override_settings(SEO_SUITE={"ROBOTS_TXT_FALLBACK": "User-agent: *\nDisallow:"}):
            assert "Disallow:" in r.render()

    def test_sitemap_urls_appended(self):
        r = RobotsTxt.objects.create(content="User-agent: *\nAllow: /")
        with override_settings(SEO_SUITE={"ROBOTS_SITEMAP_URLS": ["https://ex.test/sitemap.xml"]}):
            out = r.render()
        assert "Sitemap: https://ex.test/sitemap.xml" in out


class TestView:
    def test_serves_active_content_as_plain_text(self):
        r = RobotsTxt.objects.create(content="User-agent: *\nDisallow: /secret")
        r.activate()
        resp = Client().get("/robots.txt")
        assert resp.status_code == 200
        assert resp["Content-Type"].startswith("text/plain")
        assert b"Disallow: /secret" in resp.content

    def test_fallback_when_no_active_version(self):
        with override_settings(SEO_SUITE={"ROBOTS_TXT_FALLBACK": "User-agent: *\nDisallow: /nope"}):
            resp = Client().get("/robots.txt")
        assert resp.status_code == 200
        assert b"Disallow: /nope" in resp.content


class TestCaching:
    CACHE = {"ROBOTS_CACHE_TTL": 300}

    def test_activation_busts_cache(self, django_capture_on_commit_callbacks):
        v1 = RobotsTxt.objects.create(content="User-agent: *\nDisallow: /v1")
        v1.activate()
        with override_settings(SEO_SUITE=self.CACHE):
            client = Client()
            assert b"/v1" in client.get("/robots.txt").content  # warms cache
            with django_capture_on_commit_callbacks(execute=True):
                v2 = RobotsTxt.objects.create(content="User-agent: *\nDisallow: /v2")
                v2.activate()  # post_save + activate bust the per-site key on commit
            assert b"/v2" in client.get("/robots.txt").content

    def test_counter_recreated_after_expiry_does_not_reuse_old_body(self, django_capture_on_commit_callbacks):
        from django.core.cache import cache

        from seo_suite import cache as cache_module

        with django_capture_on_commit_callbacks(execute=True):
            v1 = RobotsTxt.objects.create(content="User-agent: *\nDisallow: /v1")
            v1.activate()
        with override_settings(SEO_SUITE=self.CACHE):
            client = Client()
            assert b"/v1" in client.get("/robots.txt").content  # warms cache
            cache.delete(cache_module._robots_gen_key())  # simulate expiry / eviction
            with django_capture_on_commit_callbacks(execute=True):
                v2 = RobotsTxt.objects.create(content="User-agent: *\nDisallow: /v2")
                v2.activate()
            assert b"/v2" in client.get("/robots.txt").content

    def test_no_cache_reflects_db_each_request(self):
        v1 = RobotsTxt.objects.create(content="User-agent: *\nDisallow: /a")
        v1.activate()
        client = Client()  # default ROBOTS_CACHE_TTL=0
        assert b"/a" in client.get("/robots.txt").content
        v2 = RobotsTxt.objects.create(content="User-agent: *\nDisallow: /b")
        v2.activate()
        assert b"/b" in client.get("/robots.txt").content


class TestAdmin:
    def _admin(self):
        from django.contrib.admin.sites import AdminSite

        from seo_suite.admin import RobotsTxtAdmin

        return RobotsTxtAdmin(RobotsTxt, AdminSite())

    def _request(self, method="post"):
        from django.contrib.messages.storage.fallback import FallbackStorage
        from django.test import RequestFactory

        request = getattr(RequestFactory(), method)("/")
        request.user = type("U", (), {"get_username": lambda self: "bob"})()
        request.session = {}
        request._messages = FallbackStorage(request)
        return request

    def test_save_publishes_immediately(self):
        admin = self._admin()
        obj = RobotsTxt(content="User-agent: *\nDisallow: /new")
        admin.save_model(self._request(), obj, form=None, change=False)
        obj.refresh_from_db()
        assert obj.created_by == "bob"
        assert obj.is_active  # save = publish

    def test_save_snapshots_previous_active(self):
        admin = self._admin()
        first = RobotsTxt(content="v1")
        admin.save_model(self._request(), first, form=None, change=False)
        second = RobotsTxt(content="v2")
        admin.save_model(self._request(), second, form=None, change=False)
        first.refresh_from_db()
        second.refresh_from_db()
        assert not first.is_active and second.is_active  # previous kept as history
        assert RobotsTxt.objects.count() == 2  # nothing overwritten
        assert RobotsTxt.get_active(None).content == "v2"

    def test_existing_version_content_is_readonly(self):
        admin = self._admin()
        existing = RobotsTxt.objects.create(content="locked")
        ro = admin.get_readonly_fields(self._request("get"), obj=existing)
        assert "content" in ro and "site_id" in ro
        # but not when adding
        ro_add = admin.get_readonly_fields(self._request("get"), obj=None)
        assert "content" not in ro_add

    def test_add_form_prefills_current_content(self):
        admin = self._admin()
        live = RobotsTxt.objects.create(content="current body")
        live.activate()
        initial = admin.get_changeform_initial_data(self._request("get"))
        assert initial.get("content") == "current body"

    def test_activate_action_rolls_back(self):
        admin = self._admin()
        v1 = RobotsTxt.objects.create(content="old")
        v1.activate()
        v2 = RobotsTxt.objects.create(content="new")
        v2.activate()
        admin.activate_selected(self._request(), RobotsTxt.objects.filter(pk=v1.pk))
        v1.refresh_from_db()
        v2.refresh_from_db()
        assert v1.is_active and not v2.is_active  # rolled back to v1


@pytest.mark.django_db(transaction=True)
class TestCacheInvalidationAfterCommit:
    def test_activation_bumps_the_robots_counter_only_at_commit(self):
        from django.db import transaction

        from seo_suite import cache as cache_module

        row = RobotsTxt.objects.create(content="User-agent: *")
        with override_settings(SEO_SUITE={"ROBOTS_CACHE_TTL": 300}):
            before = cache_module._robots_gen()
            with transaction.atomic():
                row.activate()
                assert cache_module._robots_gen() == before
            assert cache_module._robots_gen() != before


# --- Rollback permission, Sitemap: lines, publishing races ---


def _staff_user(username, *codenames):
    from django.contrib.auth import get_user_model
    from django.contrib.auth.models import Permission

    user = get_user_model().objects.create_user(username, f"{username}@example.com", "pw", is_staff=True)
    user.user_permissions.set(Permission.objects.filter(content_type__app_label="seo_suite", codename__in=codenames))
    return user


class TestRollbackPermission:
    URL = "/admin/seo_suite/robotstxt/"

    def _setup_versions(self):
        old = RobotsTxt.objects.create(content="old")
        old.activate()
        new = RobotsTxt.objects.create(content="new")
        new.activate()
        return old, new

    def _post_rollback(self, user, row):
        client = Client()
        client.force_login(user)
        return client.post(self.URL, {"action": "activate_selected", "_selected_action": [row.pk]})

    def test_view_only_user_cannot_roll_back(self):
        old, new = self._setup_versions()
        user = _staff_user("viewer", "view_robotstxt")

        self._post_rollback(user, old)

        new.refresh_from_db()
        old.refresh_from_db()
        assert new.is_active and not old.is_active

    def test_view_only_user_is_not_offered_the_action(self):
        self._setup_versions()
        client = Client()
        client.force_login(_staff_user("viewer", "view_robotstxt"))

        resp = client.get(self.URL)

        assert resp.status_code == 200
        assert b"activate_selected" not in resp.content

    def test_user_with_change_permission_can_roll_back(self):
        old, new = self._setup_versions()
        user = _staff_user("editor", "view_robotstxt", "change_robotstxt")

        self._post_rollback(user, old)

        new.refresh_from_db()
        old.refresh_from_db()
        assert old.is_active and not new.is_active


class TestSitemapLines:
    def test_fallback_gets_sitemap_lines_when_no_version_exists(self):
        conf = {"ROBOTS_TXT_FALLBACK": "User-agent: *\nDisallow: /nope", "ROBOTS_SITEMAP_URLS": ["/sitemap.xml"]}
        with override_settings(SEO_SUITE=conf, ALLOWED_HOSTS=["a.example"]):
            body = Client().get("/robots.txt", HTTP_HOST="a.example").content.decode()

        assert body == "User-agent: *\nDisallow: /nope\nSitemap: https://a.example/sitemap.xml\n"

    def test_cached_body_does_not_carry_the_first_host(self):
        RobotsTxt.objects.create(content="User-agent: *\nAllow: /").activate()
        conf = {"ROBOTS_CACHE_TTL": 300, "ROBOTS_SITEMAP_URLS": ["/sitemap.xml"]}
        with override_settings(SEO_SUITE=conf, ALLOWED_HOSTS=["a.example", "b.example"]):
            client = Client()
            first = client.get("/robots.txt", HTTP_HOST="a.example").content.decode()
            second = client.get("/robots.txt", HTTP_HOST="b.example").content.decode()

        assert "Sitemap: https://a.example/sitemap.xml" in first
        assert "Sitemap: https://b.example/sitemap.xml" in second
        assert "a.example" not in second

    def test_cached_fallback_does_not_carry_the_first_host(self):
        conf = {"ROBOTS_CACHE_TTL": 300, "ROBOTS_SITEMAP_URLS": ["/sitemap.xml"]}
        with override_settings(SEO_SUITE=conf, ALLOWED_HOSTS=["a.example", "b.example"]):
            client = Client()
            client.get("/robots.txt", HTTP_HOST="a.example")
            second = client.get("/robots.txt", HTTP_HOST="b.example").content.decode()

        assert "Sitemap: https://b.example/sitemap.xml" in second
        assert "a.example" not in second

    def test_sitemap_line_uses_canonical_domain(self):
        RobotsTxt.objects.create(content="User-agent: *").activate()
        conf = {"CANONICAL_DOMAIN": "www.example.com", "ROBOTS_SITEMAP_URLS": ["/sitemap.xml"]}
        with override_settings(SEO_SUITE=conf, ALLOWED_HOSTS=["internal.local"]):
            body = Client().get("/robots.txt", HTTP_HOST="internal.local").content.decode()

        assert "Sitemap: https://www.example.com/sitemap.xml" in body
        assert "internal.local" not in body

    def test_sitemap_line_follows_force_https_setting(self):
        RobotsTxt.objects.create(content="User-agent: *").activate()
        conf = {"FORCE_HTTPS_CANONICAL": False, "ROBOTS_SITEMAP_URLS": ["/sitemap.xml"]}
        with override_settings(SEO_SUITE=conf):
            body = Client().get("/robots.txt").content.decode()

        assert "Sitemap: http://testserver/sitemap.xml" in body

    def test_render_output_unchanged_for_existing_callers(self):
        """Guards the render()/render_body() split: same output as 0.3.0."""
        from django.test import RequestFactory

        r = RobotsTxt.objects.create(content="User-agent: *\nAllow: /\n\n")
        request = RequestFactory().get("/robots.txt", secure=True)
        conf = {"ROBOTS_SITEMAP_URLS": ["https://cdn.example/sitemap.xml", "/sitemap-news.xml"]}
        with override_settings(SEO_SUITE=conf):
            out = r.render(request)

        assert out == (
            "User-agent: *\nAllow: /\n"
            "Sitemap: https://cdn.example/sitemap.xml\n"
            "Sitemap: https://testserver/sitemap-news.xml\n"
        )

    def test_render_without_sitemaps_is_the_body(self):
        r = RobotsTxt.objects.create(content="User-agent: *\nAllow: /")
        assert r.render() == r.render_body() == "User-agent: *\nAllow: /\n"


class TestActiveMarkerFollowsSiteId:
    def test_update_fields_site_id_refreshes_marker(self):
        row = RobotsTxt.objects.create(content="x", site_id=1)
        row.activate()
        row.site_id = 2
        row.save(update_fields=["site_id"])

        row.refresh_from_db()
        assert row.active_marker == "site:2"


class TestPublishingRace:
    """A lost activation race shows an admin error instead of a 500."""

    def _client(self):
        from django.contrib.auth import get_user_model

        client = Client()
        client.force_login(get_user_model().objects.create_superuser("admin", "admin@example.com", "pw"))
        return client

    def _lose_race(self, *args, **kwargs):
        from django.db import IntegrityError

        raise IntegrityError("seo_suite_robots_single_active_per_scope")

    def test_add_view_shows_error(self, monkeypatch):
        live = RobotsTxt.objects.create(content="live")
        live.activate()
        client = self._client()
        monkeypatch.setattr(RobotsTxt, "activate", self._lose_race)

        resp = client.post(
            "/admin/seo_suite/robotstxt/add/",
            {"label": "", "site_id": "", "content": "User-agent: *\nDisallow: /new", "note": ""},
            follow=True,
        )

        assert resp.status_code == 200
        assert "Another version was published at the same time" in resp.content.decode()
        live.refresh_from_db()
        assert live.is_active  # the previous version stays live
        added = RobotsTxt.objects.exclude(pk=live.pk).get()
        assert not added.is_active  # kept as an unpublished version

    def test_rollback_action_shows_error(self, monkeypatch):
        old = RobotsTxt.objects.create(content="old")
        old.activate()
        new = RobotsTxt.objects.create(content="new")
        new.activate()
        client = self._client()
        monkeypatch.setattr(RobotsTxt, "activate", self._lose_race)

        resp = client.post(
            "/admin/seo_suite/robotstxt/",
            {"action": "activate_selected", "_selected_action": [old.pk]},
            follow=True,
        )

        assert resp.status_code == 200
        body = resp.content.decode()
        assert "Another version was published at the same time" in body
        assert "Rolled back" not in body
        new.refresh_from_db()
        assert new.is_active


class TestVersionLock:
    def test_add_inside_transaction_locks_the_scope(self, monkeypatch):
        """Inside a transaction, the next version is read after locking the scope's rows."""
        calls = []
        original = RobotsTxt._lock_scope.__func__

        def spy(cls, site_id, using):
            calls.append(site_id)
            return original(cls, site_id, using)

        monkeypatch.setattr(RobotsTxt, "_lock_scope", classmethod(spy))
        RobotsTxt.objects.create(content="a", site_id=4)  # pytest-django wraps the test in a transaction
        assert calls == [4]

    def test_activate_locks_the_scope(self, monkeypatch):
        row = RobotsTxt.objects.create(content="a", site_id=6)
        calls = []
        original = RobotsTxt._lock_scope.__func__

        def spy(cls, site_id, using):
            calls.append(site_id)
            return original(cls, site_id, using)

        monkeypatch.setattr(RobotsTxt, "_lock_scope", classmethod(spy))
        row.activate()
        assert calls == [6]


VERSION_MIGRATION = ("seo_suite", "0002_unique_robots_versions")


class TestUniqueVersions:
    """The database refuses a version number that is already taken in its scope."""

    def test_duplicate_site_version_is_refused(self):
        from django.db import IntegrityError, transaction

        RobotsTxt.objects.create(content="a", site_id=3)
        with pytest.raises(IntegrityError), transaction.atomic():
            RobotsTxt(content="b", site_id=3, version=1).save(_keep_version=True)

    @needs_conditional_unique
    def test_duplicate_all_sites_version_is_refused(self):
        from django.db import IntegrityError, transaction

        RobotsTxt.objects.create(content="a")
        with pytest.raises(IntegrityError), transaction.atomic():
            RobotsTxt(content="b", version=1).save(_keep_version=True)

    def test_same_number_in_other_scopes_is_allowed(self):
        RobotsTxt.objects.create(content="global")
        RobotsTxt(content="site 1", site_id=1, version=1).save(_keep_version=True)
        RobotsTxt(content="site 2", site_id=2, version=1).save(_keep_version=True)
        assert RobotsTxt.objects.filter(version=1).count() == 3


class TestVersionRetry:
    @staticmethod
    def _stale_next_version(monkeypatch, stale, times):
        """Make the first ``times`` reads of the maximum return ``stale``, as a concurrent add would."""
        calls = []
        original = RobotsTxt._next_version.__func__

        def fake(cls, site_id, using=None):
            calls.append(site_id)
            if len(calls) <= times:
                return stale
            return original(cls, site_id, using)

        monkeypatch.setattr(RobotsTxt, "_next_version", classmethod(fake))
        return calls

    @pytest.mark.parametrize("site_id", [pytest.param(None, marks=needs_conditional_unique), 7])
    def test_collision_retries_with_the_next_number(self, monkeypatch, site_id):
        RobotsTxt.objects.create(content="first", site_id=site_id)
        calls = self._stale_next_version(monkeypatch, stale=1, times=1)

        row = RobotsTxt.objects.create(content="second", site_id=site_id)

        assert row.version == 2
        assert len(calls) == 2
        assert sorted(RobotsTxt.objects.filter(site_id=site_id).values_list("version", flat=True)) == [1, 2]

    # All-sites rows (site_id None) rely on a conditional unique constraint,
    # which MySQL and MariaDB do not enforce; a site's scope holds everywhere.
    @pytest.mark.parametrize("site_id", [pytest.param(None, marks=needs_conditional_unique), 7])
    def test_retry_does_not_reuse_a_number_it_saw_taken(self, monkeypatch, site_id):
        RobotsTxt.objects.create(content="1", site_id=site_id)
        RobotsTxt.objects.create(content="2", site_id=site_id)
        # A stale maximum on every read: the retry still moves past the taken number.
        self._stale_next_version(monkeypatch, stale=1, times=99)
        assert RobotsTxt.objects.create(content="3", site_id=site_id).version == 3

    @pytest.mark.parametrize("site_id", [pytest.param(None, marks=needs_conditional_unique), 7])
    def test_gives_up_after_the_attempt_limit(self, monkeypatch, site_id):
        from django.db import IntegrityError

        monkeypatch.setattr(RobotsTxt, "VERSION_ATTEMPTS", 2)
        RobotsTxt.objects.create(content="1", site_id=site_id)
        RobotsTxt.objects.create(content="2", site_id=site_id)
        calls = self._stale_next_version(monkeypatch, stale=1, times=99)
        with pytest.raises(IntegrityError):
            RobotsTxt.objects.create(content="3", site_id=site_id)
        assert len(calls) == 2
        assert RobotsTxt.objects.count() == 2

    def test_other_integrity_errors_are_not_retried(self):
        """A second active row is refused once, not retried under new numbers."""
        from django.db import IntegrityError

        RobotsTxt.objects.create(content="live").activate()
        with pytest.raises(IntegrityError):
            RobotsTxt.objects.create(content="also live", is_active=True)
        assert RobotsTxt.objects.count() == 1

    def test_collision_keeps_the_surrounding_transaction_usable(self, monkeypatch):
        from django.db import transaction

        RobotsTxt.objects.create(content="first", site_id=9)
        self._stale_next_version(monkeypatch, stale=1, times=1)
        with transaction.atomic():
            row = RobotsTxt.objects.create(content="second", site_id=9)
            row.activate()
        row.refresh_from_db()
        assert row.version == 2 and row.is_active


class TestVersionMigrationCheck:
    @staticmethod
    def _check():
        import importlib

        module = importlib.import_module("seo_suite.migrations.0002_unique_robots_versions")
        return module.check_duplicate_versions

    @staticmethod
    def _migrate(target):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor

        executor = MigrationExecutor(connection)
        executor.migrate([target])

    def test_clean_data_passes(self):
        from types import SimpleNamespace

        from django.apps import apps
        from django.db import connection

        RobotsTxt.objects.create(content="g1")
        RobotsTxt.objects.create(content="g2")
        RobotsTxt.objects.create(content="s1", site_id=1)
        assert self._check()(apps, SimpleNamespace(connection=connection)) is None

    @pytest.mark.django_db(transaction=True)
    def test_duplicates_stop_the_migration_with_a_list(self):
        self._migrate(("seo_suite", "0001_initial"))
        try:
            dup_a = RobotsTxt(content="a", version=1)
            dup_a.save(_keep_version=True)
            dup_b = RobotsTxt(content="b", version=1)
            dup_b.save(_keep_version=True)
            RobotsTxt(content="s", site_id=4, version=2).save(_keep_version=True)
            RobotsTxt(content="s", site_id=4, version=2).save(_keep_version=True)
            RobotsTxt(content="single", site_id=4, version=3).save(_keep_version=True)

            with pytest.raises(RuntimeError) as excinfo:
                self._migrate(VERSION_MIGRATION)

            message = str(excinfo.value)
            assert f"all sites version=1: rows with id {dup_a.pk}, {dup_b.pk}" in message
            assert "site_id=4 version=2" in message
            assert "version=3" not in message
            assert "run migrate again" in message
            assert RobotsTxt.objects.count() == 5  # nothing deleted or renumbered
        finally:
            RobotsTxt.objects.all().delete()
            self._migrate(VERSION_MIGRATION)

        # The constraints are back once the data is clean.
        from django.db import IntegrityError

        RobotsTxt.objects.create(content="s", site_id=4)
        with pytest.raises(IntegrityError):
            RobotsTxt(content="t", site_id=4, version=1).save(_keep_version=True)
        if SUPPORTS_CONDITIONAL_UNIQUE:
            RobotsTxt.objects.create(content="a")
            with pytest.raises(IntegrityError):
                RobotsTxt(content="b", version=1).save(_keep_version=True)
