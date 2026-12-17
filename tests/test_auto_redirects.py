"""Automatic redirects when an object's URL changes (seo_suite.contrib.redirects.auto, AutoRedirectMixin)."""

import logging
from unittest import mock

import pytest
from django.apps import apps as _apps
from django.core import checks
from django.db import DatabaseError, connection, transaction
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext

if not _apps.is_installed("seo_suite.contrib.redirects"):
    pytest.skip("redirects contrib app not installed", allow_module_level=True)

from seo_suite.contrib.redirects import (  # noqa: E402
    AutoRedirectMixin,
    auto_redirects_disabled,
    match,
    record_url_change,
    register_auto_redirects,
)
from seo_suite.contrib.redirects import auto as auto_module  # noqa: E402
from seo_suite.contrib.redirects import checks as redirect_checks  # noqa: E402
from seo_suite.contrib.redirects.models import Redirect, RedirectQuerySet  # noqa: E402
from tests.testapp.models import (  # noqa: E402
    AutoArticle,
    AutoArticleProxy,
    AutoFeature,
    AutoSection,
    RegisteredDoc,
)

pytestmark = pytest.mark.django_db


@pytest.fixture
def commit(django_capture_on_commit_callbacks):
    """Run the block, then the on-commit callbacks it registered (as a real commit would)."""

    def run():
        return django_capture_on_commit_callbacks(execute=True)

    return run


def article(slug="a", **kwargs):
    return AutoArticle.objects.create(slug=slug, **kwargs)


def loaded(obj):
    """The row as the site loads it (``from_db``), so the snapshot is the stored one."""
    return type(obj).objects.get(pk=obj.pk)


def rules():
    return sorted(Redirect.objects.values_list("source", "target", "auto_created"))


def move(obj, commit, **changes):
    for name, value in changes.items():
        setattr(obj, name, value)
    with commit():
        obj.save()
    return obj


# --- the basic case ---------------------------------------------------------------


class TestCreatesRedirect:
    def test_slug_change_creates_a_301_after_commit(self, commit):
        a = loaded(article("old"))
        move(a, commit, slug="new")
        r = Redirect.objects.get()
        assert (r.source, r.target, r.status) == ("/articles/old", "/articles/new/", 301)
        assert r.auto_created is True
        assert r.source_object == f"testapp.autoarticle:{a.pk}"
        assert r.site_id is None and r.language == "" and r.keep_query is True

    def test_nothing_before_the_commit(self, django_capture_on_commit_callbacks):
        a = loaded(article("old"))
        a.slug = "new"
        with django_capture_on_commit_callbacks(execute=False) as callbacks:
            a.save()
        assert len(callbacks) == 2  # the snapshot promotion and the redirect
        assert not Redirect.objects.exists()

    def test_nothing_after_a_rollback(self, django_capture_on_commit_callbacks):
        a = loaded(article("old"))
        a.slug = "new"
        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            with pytest.raises(RuntimeError), transaction.atomic():
                a.save()
                raise RuntimeError("rollback")
        assert callbacks == []
        assert not Redirect.objects.exists()

    def test_the_old_url_redirects(self, commit):
        a = loaded(article("old"))
        move(a, commit, slug="new")
        found = match("/articles/old/", None)
        assert found.status == 301 and found.target == "/articles/new/"

    @override_settings(MIDDLEWARE=["seo_suite.contrib.redirects.middleware.RedirectMiddleware"])
    def test_the_middleware_answers_the_old_url(self, commit):
        a = loaded(article("old"))
        move(a, commit, slug="new")
        response = Client().get("/articles/old/?utm=1")
        assert response.status_code == 301
        assert response["Location"] == "/articles/new/?utm=1"

    def test_unchanged_save_creates_nothing(self, commit):
        a = loaded(article("same"))
        move(a, commit, title="Retitled")
        assert not Redirect.objects.exists()

    def test_new_object_creates_nothing(self, commit):
        with commit():
            article("fresh")
        assert not Redirect.objects.exists()

    def test_same_instance_moved_twice_without_reloading(self, commit):
        a = loaded(article("one"))
        move(a, commit, slug="two")
        move(a, commit, slug="three")
        assert rules() == [("/articles/one", "/articles/three/", True), ("/articles/two", "/articles/three/", True)]

    def test_created_instance_then_moved(self, commit):
        a = article("first")  # never loaded: the snapshot comes from the save
        move(a, commit, slug="second")
        assert rules() == [("/articles/first", "/articles/second/", True)]

    def test_foreign_key_change(self, commit):
        news, blog = AutoSection.objects.create(slug="news"), AutoSection.objects.create(slug="blog")
        a = AutoArticle.objects.select_related("section").get(pk=article("x", section=news).pk)
        move(a, commit, section=blog)
        assert rules() == [("/news/articles/x", "/blog/articles/x/", True)]

    def test_foreign_key_change_by_id(self, commit):
        news, blog = AutoSection.objects.create(slug="news"), AutoSection.objects.create(slug="blog")
        a = loaded(article("x", section=news))
        a.section  # noqa: B018 - cache the old related object
        move(a, commit, section_id=blog.pk)
        assert rules() == [("/news/articles/x", "/blog/articles/x/", True)]

    def test_site_scope_from_the_hook(self, commit):
        a = loaded(article("old", site=3))
        move(a, commit, slug="new")
        r = Redirect.objects.get()
        assert (r.site_id, r.site_scope) == (3, 3)

    def test_site_change_creates_no_cross_site_rule(self, commit):
        a = loaded(article("old", site=3))
        move(a, commit, slug="new", site=4)
        assert not Redirect.objects.exists()

    def test_proxy_instances_are_tracked(self, commit):
        a = AutoArticleProxy.objects.get(pk=article("old").pk)
        move(a, commit, slug="new")
        r = Redirect.objects.get()
        assert r.source_object == f"testapp.autoarticle:{a.pk}"  # the concrete model's label

    def test_update_fields_without_the_tracked_field(self, commit):
        a = loaded(article("old"))
        a.slug, a.title = "new", "t"
        with commit():
            a.save(update_fields=["title"])
        assert not Redirect.objects.exists()

    def test_update_fields_with_the_tracked_field(self, commit):
        a = loaded(article("old"))
        a.slug = "new"
        with commit():
            a.save(update_fields=["slug"])
        assert rules() == [("/articles/old", "/articles/new/", True)]

    def test_refresh_from_db_resets_the_stored_values(self, commit):
        a = loaded(article("one"))
        AutoArticle.objects.filter(pk=a.pk).update(slug="two")  # bypasses save(): not tracked
        a.refresh_from_db()
        move(a, commit, slug="three")
        assert rules() == [("/articles/two", "/articles/three/", True)]

    def test_deferred_tracked_field_is_read_once(self, commit, django_assert_num_queries):
        a = AutoArticle.objects.defer("slug").get(pk=article("old").pk)
        a.slug = "new"
        with commit(), django_assert_num_queries(2):  # SELECT of the deferred slug, UPDATE
            a.save(update_fields=["slug"])
        assert rules() == [("/articles/old", "/articles/new/", True)]

    def test_update_fields_generator(self, commit):
        a = loaded(article("old"))
        a.slug = "new"
        with commit():
            a.save(update_fields=(name for name in ["slug"]))
        assert AutoArticle.objects.get(pk=a.pk).slug == "new"
        assert rules() == [("/articles/old", "/articles/new/", True)]

    def test_update_fields_by_attname(self, commit):
        news, blog = AutoSection.objects.create(slug="news"), AutoSection.objects.create(slug="blog")
        a = loaded(article("x", section=news))
        a.section_id = blog.pk
        with commit():
            a.save(update_fields=["section_id"])
        assert rules() == [("/news/articles/x", "/blog/articles/x/", True)]

    def test_positional_save_arguments(self, commit):
        import warnings

        import django

        if django.VERSION >= (6, 0):
            pytest.skip("Django 6 removed positional save() arguments")
        a = loaded(article("old"))
        a.slug, a.title = "new", "t"
        with commit(), warnings.catch_warnings():
            warnings.simplefilter("ignore")
            a.save(False, False, None, ["title"])
        assert AutoArticle.objects.get(pk=a.pk).slug == "old"
        assert not Redirect.objects.exists()

    def test_rolled_back_save_is_forgotten(self, commit):
        a = loaded(article("a"))
        a.slug = "b"
        with commit(), pytest.raises(RuntimeError), transaction.atomic():
            a.save()
            raise RuntimeError("rollback")
        move(a, commit, slug="c")
        assert rules() == [("/articles/a", "/articles/c/", True)]

    def test_two_saves_in_one_transaction(self, commit):
        a = loaded(article("a"))
        with commit(), transaction.atomic():
            a.slug = "b"
            a.save()
            a.slug = "c"
            a.save()
        assert rules() == [("/articles/a", "/articles/c/", True)]  # /b was never public

    def test_partial_refresh_from_db(self, commit):
        a = loaded(article("one"))
        AutoArticle.objects.filter(pk=a.pk).update(slug="two")
        a.refresh_from_db(fields=["slug"])
        move(a, commit, slug="three")
        assert rules() == [("/articles/two", "/articles/three/", True)]

    def test_multi_table_child(self, commit):
        f = AutoFeature.objects.get(pk=AutoFeature.objects.create(slug="old").pk)
        move(f, commit, slug="new")
        r = Redirect.objects.get()
        assert (r.source, r.source_object) == ("/articles/old", f"testapp.autofeature:{f.pk}")

    def test_cached_lookup_expires_after_the_commit(self, commit, settings):
        settings.SEO_SUITE = {**settings.SEO_SUITE, "CACHE_TTL": 60}
        Redirect.objects.create(source="/articles/old", target="/articles/stale/", auto_created=True)
        assert match("/articles/old", None).target == "/articles/stale/"  # cached now
        move(loaded(article("old")), commit, slug="new")
        assert match("/articles/old", None).target == "/articles/new/"

    def test_invalidates_once_per_change_and_not_without_one(self, commit):
        a = loaded(article("old"))
        with mock.patch.object(auto_module, "invalidate_redirects") as invalidate:
            move(a, commit, slug="new")
            assert invalidate.call_count == 1
            invalidate.reset_mock()
            with commit():
                article("unrelated")  # a new live object: looked up, nothing to delete
            invalidate.assert_not_called()

    def test_async_save(self, commit):
        from asgiref.sync import async_to_sync

        a = loaded(article("old"))
        a.slug = "new"
        with commit():
            async_to_sync(a.asave)()
        assert rules() == [("/articles/old", "/articles/new/", True)]


# --- liveness ---------------------------------------------------------------------


class TestLiveness:
    def test_draft_to_draft(self, commit):
        a = loaded(article("old", status="draft"))
        move(a, commit, slug="new")
        assert not Redirect.objects.exists()

    def test_draft_to_live(self, commit):
        a = loaded(article("old", status="draft"))
        move(a, commit, slug="new", status="published")
        assert not Redirect.objects.exists()

    def test_live_to_draft(self, commit):
        a = loaded(article("old"))
        move(a, commit, slug="new", status="draft")
        assert not Redirect.objects.exists()

    def test_status_alone_creates_nothing(self, commit):
        a = loaded(article("old", status="draft"))
        move(a, commit, status="published")
        assert not Redirect.objects.exists()


# --- chains, loops, reuse ---------------------------------------------------------


class TestChains:
    def test_a_b_c_collapses(self, commit):
        a = loaded(article("a"))
        move(a, commit, slug="b")
        move(loaded(a), commit, slug="c")
        assert rules() == [("/articles/a", "/articles/c/", True), ("/articles/b", "/articles/c/", True)]

    def test_a_b_a_leaves_only_b_a(self, commit):
        a = loaded(article("a"))
        move(a, commit, slug="b")
        move(loaded(a), commit, slug="a")
        assert rules() == [("/articles/b", "/articles/a/", True)]

    def test_a_b_a_b_reuses_the_rule(self, commit):
        a = loaded(article("a"))
        for slug in ("b", "a", "b"):
            move(loaded(a), commit, slug=slug)
        assert rules() == [("/articles/a", "/articles/b/", True)]

    def test_manual_rule_to_the_old_url_is_flattened(self, commit):
        Redirect.objects.create(source="/legacy", target="/articles/old/")
        move(loaded(article("old")), commit, slug="new")
        assert ("/legacy", "/articles/new/", False) in rules()

    def test_rule_with_a_query_in_its_target_is_left(self, commit):
        Redirect.objects.create(source="/legacy", target="/articles/old/?ref=x")
        move(loaded(article("old")), commit, slug="new")
        assert ("/legacy", "/articles/old/?ref=x", False) in rules()

    def test_410_rules_are_not_touched(self, commit):
        Redirect.objects.create(source="/gone", target="", status=410)
        move(loaded(article("old")), commit, slug="new")
        assert Redirect.objects.get(source="/gone").status == 410

    def test_flatten_keeps_other_sites(self, commit):
        Redirect.objects.create(source="/legacy", target="/articles/old/", site_id=7)
        move(loaded(article("old", site=3)), commit, slug="new")
        assert Redirect.objects.get(source="/legacy").target == "/articles/old/"

    def test_flatten_from_an_all_sites_rule_covers_site_rules(self, commit):
        Redirect.objects.create(source="/legacy", target="/articles/old/", site_id=7)
        move(loaded(article("old")), commit, slug="new")
        assert Redirect.objects.get(source="/legacy").target == "/articles/new/"

    def test_flatten_never_makes_a_self_redirect(self, commit):
        Redirect.objects.create(source="/articles/new", target="/articles/old/")  # hand-written, new → old
        move(loaded(article("old")), commit, slug="new")
        assert Redirect.objects.get(source="/articles/new").target == "/articles/old/"  # kept, not new → new

    def test_reuse_of_an_old_url_by_a_new_object_removes_the_auto_rule(self, commit):
        move(loaded(article("a")), commit, slug="b")
        with commit():
            article("a")
        assert rules() == []

    def test_reuse_of_an_old_url_by_a_moved_object_removes_the_auto_rule(self, commit):
        move(loaded(article("a")), commit, slug="b")
        move(loaded(article("x")), commit, slug="a")
        assert rules() == [("/articles/x", "/articles/a/", True)]

    def test_reuse_by_a_published_draft_removes_the_auto_rule(self, commit):
        move(loaded(article("a")), commit, slug="b")
        move(loaded(article("draft", status="draft")), commit, slug="a", status="published")
        assert rules() == []

    def test_reuse_by_a_draft_keeps_the_rule(self, commit):
        move(loaded(article("a")), commit, slug="b")
        with commit():
            article("a", status="draft")
        assert rules() == [("/articles/a", "/articles/b/", True)]

    def test_manual_rule_whose_source_is_live_again_is_kept_and_logged(self, commit, caplog):
        Redirect.objects.create(source="/articles/a", target="/elsewhere/")
        with caplog.at_level(logging.WARNING, logger="seo_suite"), commit():
            article("a")
        assert Redirect.objects.get().target == "/elsewhere/"
        assert "written by hand" in caplog.text

    def test_manual_rule_holding_the_old_source_wins(self, commit, caplog):
        Redirect.objects.create(source="/articles/old", target="/chosen/")
        with caplog.at_level(logging.WARNING, logger="seo_suite"):
            move(loaded(article("old")), commit, slug="new")
        assert rules() == [("/articles/old", "/chosen/", False)]
        assert "written by hand already answers" in caplog.text

    def test_disabled_auto_rule_is_enabled_again(self, commit):
        a = loaded(article("a"))
        move(a, commit, slug="b")
        Redirect.objects.update(enabled=False)
        move(loaded(a), commit, slug="a")
        move(loaded(a), commit, slug="b")
        assert Redirect.objects.get().enabled is True

    def test_concurrent_duplicate_is_retried(self, commit):
        # Another process created the rule between the update and the insert.
        Redirect.objects.create(source="/articles/old", target="/articles/stale/", auto_created=True)
        Redirect.objects.filter(source="/articles/old").update(auto_created=True)
        real_update = RedirectQuerySet.update
        calls = []

        def first_update_misses(self, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                return 0
            return real_update(self, **kwargs)

        a = loaded(article("old"))
        with mock.patch.object(RedirectQuerySet, "update", first_update_misses):
            move(a, commit, slug="new")
        assert rules() == [("/articles/old", "/articles/new/", True)]
        assert len(calls) >= 2


# --- failure isolation ------------------------------------------------------------


class TestFailures:
    def test_broken_new_url_does_not_break_the_save(self, commit, caplog):
        a = loaded(article("fine"))
        with caplog.at_level(logging.ERROR, logger="seo_suite"):
            move(a, commit, slug="boom")
        assert AutoArticle.objects.get(pk=a.pk).slug == "boom"
        assert not Redirect.objects.exists()
        assert "automatic redirect" in caplog.text

    def test_broken_old_url_does_not_break_the_save(self, commit, caplog):
        a = loaded(article("boom"))
        with caplog.at_level(logging.ERROR, logger="seo_suite"):
            move(a, commit, slug="fine")
        assert AutoArticle.objects.get(pk=a.pk).slug == "fine"
        assert not Redirect.objects.exists()
        assert "could not read the old URL" in caplog.text

    def test_broken_is_live_does_not_break_the_save(self, commit, caplog):
        a = loaded(article("old"))
        with (
            mock.patch.object(AutoArticle, "seo_is_live", side_effect=ValueError("x")),
            caplog.at_level(logging.ERROR, logger="seo_suite"),
        ):
            move(a, commit, slug="new")
        assert AutoArticle.objects.get(pk=a.pk).slug == "new"

    def test_redirect_write_error_does_not_break_the_save(self, commit, caplog):
        a = loaded(article("old"))
        with (
            mock.patch.object(RedirectQuerySet, "update", side_effect=DatabaseError("down")),
            caplog.at_level(logging.ERROR, logger="seo_suite"),
        ):
            move(a, commit, slug="new")
        assert AutoArticle.objects.get(pk=a.pk).slug == "new"
        assert "writing an automatic redirect failed" in caplog.text

    def test_a_failing_save_records_nothing(self, commit):
        a = loaded(article("old"))
        a.slug = "new"
        with commit(), mock.patch("django.db.models.Model.save_base", side_effect=DatabaseError("x")):
            with pytest.raises(DatabaseError):
                a.save()
        assert not Redirect.objects.exists()

    def test_redirects_app_missing_logs_and_skips(self, commit, caplog):
        a = loaded(article("old"))
        real = _apps.is_installed
        with (
            mock.patch.object(_apps, "is_installed", lambda name: False if name == auto_module.APP else real(name)),
            caplog.at_level(logging.WARNING, logger="seo_suite"),
        ):
            move(a, commit, slug="new")
        assert not Redirect.objects.exists()
        assert "INSTALLED_APPS" in caplog.text

    def test_disabled_context(self, commit):
        a = loaded(article("old"))
        with auto_redirects_disabled():
            move(a, commit, slug="new")
        assert not Redirect.objects.exists()
        move(a, commit, slug="newer")  # the snapshot followed the disabled save
        assert rules() == [("/articles/new", "/articles/newer/", True)]

    def test_loaddata_style_raw_save_is_skipped(self, commit):
        doc = RegisteredDoc.objects.get(pk=RegisteredDoc.objects.create(slug="old").pk)
        doc.slug = "new"
        with commit():
            doc.save_base(raw=True)
        assert not Redirect.objects.exists()


# --- query cost -------------------------------------------------------------------


class TestQueryCost:
    def test_loading_and_rendering_adds_no_query(self, django_assert_num_queries):
        for i in range(5):
            article(f"a{i}")
        with (
            mock.patch.object(AutoArticle, "get_absolute_url") as url,
            django_assert_num_queries(1),
        ):
            items = list(AutoArticle.objects.all())
        assert len(items) == 5
        url.assert_not_called()

    @override_settings(MIDDLEWARE=["seo_suite.contrib.redirects.middleware.RedirectMiddleware"])
    def test_page_view_adds_no_query(self, commit, django_assert_num_queries):
        move(loaded(article("old")), commit, slug="new")
        client = Client()
        client.get("/prime-the-site-cache/")  # django.contrib.sites caches the site after its first query
        with django_assert_num_queries(0):
            assert client.get("/en/about/").status_code == 200
        with django_assert_num_queries(1):  # F01's one lookup; the automatic rule adds nothing to it
            assert client.get("/articles/old/").status_code == 301
        with django_assert_num_queries(1):
            assert client.get("/missing/").status_code == 404

    def test_unchanged_save_adds_no_query(self, commit, django_assert_num_queries):
        a = loaded(article("same"))
        a.title = "t"
        with commit(), django_assert_num_queries(1):  # the UPDATE; the commit work runs no query
            a.save()
        assert not Redirect.objects.exists()

    def test_changed_save_adds_no_query_before_the_commit(self, django_capture_on_commit_callbacks):
        a = loaded(article("old"))
        a.slug = "new"
        with django_capture_on_commit_callbacks(execute=False), CaptureQueriesContext(connection) as ctx:
            a.save()
        assert len(ctx.captured_queries) == 1  # the UPDATE

    def test_changed_save_on_commit_first_move(self, django_capture_on_commit_callbacks):
        a = loaded(article("old"))
        a.slug = "new"
        with django_capture_on_commit_callbacks(execute=False) as callbacks:
            a.save()
        with CaptureQueriesContext(connection) as ctx:
            for callback in callbacks:
                callback()
        statements = [q["sql"] for q in ctx.captured_queries if "SAVEPOINT" not in q["sql"]]
        # update (no auto rule yet), insert, flatten, look-up of rules from the new URL
        assert len(statements) == 4, statements

    def test_changed_save_on_commit_worst_case(self, commit, django_capture_on_commit_callbacks):
        a = loaded(article("a"))
        move(a, commit, slug="b")
        move(loaded(a), commit, slug="a")
        a = loaded(a)
        a.slug = "b"
        with django_capture_on_commit_callbacks(execute=False) as callbacks:
            a.save()
        with CaptureQueriesContext(connection) as ctx:
            for callback in callbacks:
                callback()
        statements = [q["sql"] for q in ctx.captured_queries if "SAVEPOINT" not in q["sql"]]
        # The worst case: /a's automatic rule was deleted when the article came back, so the update
        # misses and the insert follows; flatten; the look-up finds /b → /a, which is deleted.
        verbs = [sql.split()[0] for sql in statements]
        assert verbs == ["UPDATE", "INSERT", "UPDATE", "SELECT", "DELETE"], statements

    def test_changed_save_on_commit_rule_exists(self, django_capture_on_commit_callbacks):
        Redirect.objects.create(source="/articles/old", target="/articles/stale/", auto_created=True)
        a = loaded(article("old"))
        a.slug = "new"
        with django_capture_on_commit_callbacks(execute=False) as callbacks:
            a.save()
        with CaptureQueriesContext(connection) as ctx:
            for callback in callbacks:
                callback()
        assert [q["sql"].split()[0] for q in ctx.captured_queries] == ["UPDATE", "UPDATE", "SELECT"]
        assert Redirect.objects.get().target == "/articles/new/"

    def test_changed_foreign_key_costs_one_more_query(self, django_capture_on_commit_callbacks):
        news, blog = AutoSection.objects.create(slug="news"), AutoSection.objects.create(slug="blog")
        a = loaded(article("x", section=news))  # section not loaded yet
        a.section_id = blog.pk
        with django_capture_on_commit_callbacks(execute=False), CaptureQueriesContext(connection) as ctx:
            a.save()
        # old section, UPDATE, new section (both URLs read the section's slug)
        assert len(ctx.captured_queries) == 3

    def test_hand_built_instance_falls_back_to_one_select(self, commit, django_assert_num_queries):
        stored = article("old")
        a = AutoArticle(pk=stored.pk, slug="new", status="published")
        with commit(), django_assert_num_queries(2 + 4, exact=False):
            a.save()
        assert rules() == [("/articles/old", "/articles/new/", True)]

    def test_hand_built_instance_select_count_before_commit(self, django_capture_on_commit_callbacks):
        stored = article("old")
        a = AutoArticle(pk=stored.pk, slug="new", status="published")
        with django_capture_on_commit_callbacks(execute=False), CaptureQueriesContext(connection) as ctx:
            a.save()
        sql = [q["sql"].split()[0] for q in ctx.captured_queries]
        assert sql == ["SELECT", "UPDATE"]

    def test_new_live_object_costs_one_query_on_commit(self, django_capture_on_commit_callbacks):
        with django_capture_on_commit_callbacks(execute=False) as callbacks:
            article("fresh")
        with CaptureQueriesContext(connection) as ctx:
            for callback in callbacks:
                callback()
        assert len(ctx.captured_queries) == 1


# --- record_url_change ------------------------------------------------------------


class TestRecordUrlChange:
    def test_paths(self, commit):
        with commit():
            assert record_url_change("/a/", "/b/", source_object="shop.category:4") is True
        r = Redirect.objects.get()
        assert (r.source, r.target, r.source_object, r.auto_created) == ("/a", "/b/", "shop.category:4", True)

    def test_same_path_is_nothing(self, commit):
        with commit():
            assert record_url_change("/a/", "/a") is False
        assert not Redirect.objects.exists()

    @override_settings(ALLOWED_HOSTS=["example.com"])
    def test_absolute_urls_on_an_allowed_host(self, commit):
        with commit():
            assert record_url_change("https://example.com/a/", "https://example.com/b/?x=1#frag") is True
        assert rules() == [("/a", "/b/?x=1", True)]

    @override_settings(ALLOWED_HOSTS=["example.com"])
    @pytest.mark.parametrize(
        ("old", "new"),
        [
            ("/a/", "https://evil.example/b/"),
            ("https://evil.example/a/", "/b/"),
            ("/a/", "//evil.example/b/"),
            ("/a/", "/\\evil.example/b/"),
            ("/a/", "javascript:alert(1)"),
            ("/a/", "relative/b/"),
            ("/a/", ""),
            ("/a/", None),
            ("/a/", "/b/\n"),
            ("/a/", "/b%0d%0aSet-Cookie:x/"),
            ("ftp://example.com/a/", "/b/"),
        ],
    )
    def test_refused_urls(self, commit, caplog, old, new):
        with caplog.at_level(logging.WARNING, logger="seo_suite"), commit():
            assert record_url_change(old, new) is False
        assert not Redirect.objects.exists()

    @override_settings(ALLOWED_HOSTS=["a.example", "b.example"])
    def test_two_hosts_are_refused(self, commit):
        with commit():
            assert record_url_change("https://a.example/x/", "https://b.example/y/") is False

    def test_script_prefix_is_removed(self, commit):
        from django.urls import set_script_prefix

        set_script_prefix("/site/")
        try:
            with commit():
                record_url_change("/site/a/", "/site/b/")
        finally:
            set_script_prefix("/")
        assert rules() == [("/a", "/b/", True)]

    @pytest.mark.parametrize("new", ["/site//evil.example/", "/site/\\evil.example/"])
    def test_script_prefix_cannot_uncover_another_host(self, commit, new):
        from django.urls import set_script_prefix

        set_script_prefix("/site/")
        try:
            with commit():
                assert record_url_change("/site/a/", new) is False
        finally:
            set_script_prefix("/")
        assert not Redirect.objects.exists()

    def test_script_prefix_without_its_slash(self, commit):
        from django.urls import set_script_prefix

        set_script_prefix("/site/")
        try:
            with commit():
                record_url_change("/site/old/", "/site")
        finally:
            set_script_prefix("/")
        assert rules() == [("/old", "/", True)]

    def test_site_and_language(self, commit):
        with commit():
            record_url_change("/a/", "/b/", site_id=2, language="pt_BR")
        r = Redirect.objects.get()
        assert (r.site_id, r.language) == (2, "pt-br")

    @pytest.mark.parametrize("site_id", [0, -1, "2", True, 1.5])
    def test_bad_site_id(self, site_id):
        with pytest.raises(ValueError):
            record_url_change("/a/", "/b/", site_id=site_id)

    def test_bad_language(self):
        with pytest.raises(ValueError):
            record_url_change("/a/", "/b/", language="not a language")

    def test_long_source_object_is_cut(self, commit):
        with commit():
            record_url_change("/a/", "/b/", source_object="x" * 300)
        assert len(Redirect.objects.get().source_object) == 255

    def test_disabled(self, commit):
        with auto_redirects_disabled(), commit():
            assert record_url_change("/a/", "/b/") is False

    def test_too_long(self, commit):
        with commit():
            assert record_url_change("/a/", "/" + "b" * 2100) is False

    def test_children_example(self, commit):
        # The documented pattern for descendants: one call per child.
        with commit():
            for child in ("x", "y"):
                record_url_change(f"/old-cat/{child}/", f"/new-cat/{child}/", source_object="shop.category:1")
        assert rules() == [("/old-cat/x", "/new-cat/x/", True), ("/old-cat/y", "/new-cat/y/", True)]

    def test_percent_encoded_paths(self, commit):
        with commit():
            record_url_change("/caf%C3%A9/", "/tea/")
        assert match("/café/", None).target == "/tea/"


# --- registry ---------------------------------------------------------------------


class TestRegistry:
    def test_registered_model(self, commit):
        doc = RegisteredDoc.objects.get(pk=RegisteredDoc.objects.create(slug="old").pk)
        move(doc, commit, slug="new")
        r = Redirect.objects.get()
        assert (r.source, r.target, r.source_object) == ("/docs/old", "/docs/new/", f"testapp.registereddoc:{doc.pk}")

    def test_registered_model_liveness(self, commit):
        doc = RegisteredDoc.objects.get(pk=RegisteredDoc.objects.create(slug="old", public=False).pk)
        move(doc, commit, slug="new")
        assert not Redirect.objects.exists()

    def test_registered_model_refresh_from_db(self, commit):
        doc = RegisteredDoc.objects.get(pk=RegisteredDoc.objects.create(slug="one").pk)
        RegisteredDoc.objects.filter(pk=doc.pk).update(slug="two")
        doc.refresh_from_db()
        move(doc, commit, slug="three")
        assert rules() == [("/docs/two", "/docs/three/", True)]

    def test_loading_gives_no_from_db_deprecation_warning(self):
        """Django 6.1 deprecates a ``from_db()`` that does not accept ``fetch_mode``."""
        import warnings

        RegisteredDoc.objects.create(slug="doc")
        article("art")
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            assert [d.slug for d in RegisteredDoc.objects.all()] == ["doc"]
            assert [a.slug for a in AutoArticle.objects.all()] == ["art"]

    def test_registering_twice_replaces(self):
        config = auto_module.registered_models()[RegisteredDoc]
        try:
            register_auto_redirects(RegisteredDoc, fields=["slug", "public"])
            assert auto_module.registered_models()[RegisteredDoc].fields == ("slug", "public")
        finally:
            register_auto_redirects(RegisteredDoc, fields=config.fields, is_live=config.is_live)

    @pytest.mark.parametrize(
        ("kwargs", "error"),
        [
            ({"fields": ()}, ValueError),
            ({"fields": "slug"}, ValueError),
            ({"fields": ("slug",), "is_live": "yes"}, TypeError),
        ],
    )
    def test_bad_registration(self, kwargs, error):
        with pytest.raises(error):
            register_auto_redirects(RegisteredDoc, **kwargs)

    def test_mixin_models_cannot_be_registered(self):
        with pytest.raises(ValueError):
            register_auto_redirects(AutoArticle, fields=("slug",))

    def test_lazy_export(self):
        import seo_suite.contrib.redirects as package

        assert package.AutoRedirectMixin is AutoRedirectMixin
        assert "AutoRedirectMixin" in dir(package)


# --- system check -----------------------------------------------------------------


class TestCheck:
    def test_valid_configuration_is_silent(self):
        assert redirect_checks.check_auto_redirect_models() == []

    @pytest.mark.parametrize(
        ("fields", "text"),
        [
            ((), "names no field"),
            ("slug", "names no field"),
            (("nope",), "'nope'"),
        ],
    )
    def test_bad_fields(self, fields, text):
        with mock.patch.object(AutoArticle, "seo_redirect_fields", fields):
            errors = redirect_checks.check_auto_redirect_models()
        assert {e.obj for e in errors} == {AutoArticle, AutoFeature}  # the child inherits the setting
        errors = [e for e in errors if e.obj is AutoArticle]
        assert [e.id for e in errors] == ["seo_suite.E021"]
        assert text in errors[0].msg
        assert isinstance(errors[0], checks.Error)

    def test_registered_model_without_get_absolute_url(self):
        with mock.patch.dict(auto_module._registry, {AutoSection: auto_module.AutoRedirectConfig(("slug",))}):
            errors = redirect_checks.check_auto_redirect_models()
        assert [e.id for e in errors] == ["seo_suite.E021"]
        assert "get_absolute_url" in errors[0].msg


class TestAdminEdits:
    def test_a_rule_edited_in_the_admin_is_no_longer_automatic(self, commit, admin_client):
        a = loaded(article("a"))
        move(a, commit, slug="b")
        r = Redirect.objects.get()
        response = admin_client.post(
            f"/admin/seo_suite_redirects/redirect/{r.pk}/change/",
            {
                "source": r.source,
                "match_type": "exact",
                "language": "",
                "target": "/chosen/",
                "status": 302,
                "keep_query": "on",
                "enabled": "on",
                "note": "",
            },
        )
        assert response.status_code == 302, response.content[:500]
        r.refresh_from_db()
        assert (r.target, r.auto_created) == ("/chosen/", False)
        move(loaded(a), commit, slug="a")  # coming back must not delete the editor's rule
        move(loaded(a), commit, slug="c")  # nor overwrite it
        assert Redirect.objects.get(pk=r.pk).target == "/chosen/"
