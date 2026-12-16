"""Features tuned on the preferences page: IndexNow batch size and pacing, the news sitemap title."""

import contextlib
import datetime
import gc
from io import StringIO

import pytest
from django.apps import apps as django_apps
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.utils import timezone

from seo_suite import preferences
from seo_suite.indexnow import client as client_module
from seo_suite.indexnow import tuning as tuning_module
from seo_suite.indexnow.checks import check_indexnow_config, check_indexnow_settings
from seo_suite.indexnow.config import indexnow_config, parse
from seo_suite.indexnow.tuning import Pacer, Tuning, tuning
from seo_suite.models import Preference
from seo_suite.preferences import preference_registry
from seo_suite.sitemaps import NewsSitemap
from seo_suite.sitemaps.render import render_section_page
from tests.indexnow_helpers import HOST, KEY, FakeOpener, indexnow_settings
from tests.testapp.models import NewsArticle

pytestmark = pytest.mark.django_db

INDEXNOW_APP = django_apps.is_installed("seo_suite.contrib.indexnow")


@pytest.fixture
def opener(monkeypatch):
    fake = FakeOpener()
    monkeypatch.setattr(client_module, "OPENER", fake)
    return fake


@pytest.fixture
def sleeps(monkeypatch):
    """Record the pauses instead of sleeping."""
    calls = []
    monkeypatch.setattr(tuning_module.time, "sleep", calls.append)
    return calls


@pytest.fixture
def on(settings, opener):
    settings.SEO_SUITE = indexnow_settings(dict(settings.SEO_SUITE))
    return opener


# -- IndexNow: settings and validation -----------------------------------------------------------------
class TestIndexNowSettings:
    def test_defaults_follow_the_official_guidance(self):
        config = parse({"KEY": KEY})
        assert (config.batch_size, config.request_pause, config.max_requests_per_run) == (10_000, 1.0, 0)
        assert tuning() == Tuning(batch_size=10_000, pause=1.0, max_requests=0)

    @pytest.mark.parametrize(
        "extra",
        [
            {"BATCH_SIZE": 0},
            {"BATCH_SIZE": 10_001},
            {"BATCH_SIZE": True},
            {"BATCH_SIZE": 5.0},
            {"REQUEST_PAUSE": -1},
            {"REQUEST_PAUSE": 61},
            {"REQUEST_PAUSE": float("nan")},
            {"MAX_REQUESTS_PER_RUN": -1},
            {"MAX_REQUESTS_PER_RUN": 100_001},
            {"MAX_REQUESTS_PER_RUN": "3"},
        ],
    )
    def test_bad_values_are_e044_and_turn_indexnow_off(self, settings, extra):
        config = parse({"KEY": KEY, **extra})
        assert not config.enabled and config.problems
        assert (config.batch_size, config.request_pause, config.max_requests_per_run) == (10_000, 1.0, 0)
        settings.SEO_SUITE = indexnow_settings(dict(settings.SEO_SUITE), **extra)
        assert "seo_suite.E044" in [m.id for m in [*check_indexnow_settings(), *check_indexnow_config()]]

    def test_settings_values_and_saved_values(self, settings, django_capture_on_commit_callbacks):
        settings.SEO_SUITE = indexnow_settings(
            dict(settings.SEO_SUITE), BATCH_SIZE=100, REQUEST_PAUSE=0.5, MAX_REQUESTS_PER_RUN=3
        )
        assert tuning() == Tuning(100, 0.5, 3)
        with django_capture_on_commit_callbacks(execute=True):
            preferences.set_value("INDEXNOW_BATCH_SIZE", 50)
            preferences.set_value("INDEXNOW_REQUEST_PAUSE", 0)
        assert tuning() == Tuning(50, 0.0, 3)


class TestPacer:
    def test_pause_between_requests_not_before_the_first(self):
        now = [0.0]
        slept = []
        pacer = Pacer(Tuning(pause=2.0), sleep=lambda s: (slept.append(s), now.__setitem__(0, now[0] + s)),
                      clock=lambda: now[0])  # fmt: skip
        pacer.before_request()
        pacer.after_request()
        now[0] += 0.5
        pacer.before_request()
        assert slept == [1.5]

    def test_pause_past_the_deadline_stops_instead_of_shortening(self):
        """Code review: past --max-seconds the requests must not go out back to back."""
        now = [0.0]
        slept = []
        pacer = Pacer(Tuning(pause=30.0), sleep=slept.append, clock=lambda: now[0])
        pacer.deadline = 4.0
        pacer.after_request()
        assert pacer.before_request() is False and slept == []
        assert pacer.before_request(deadline=None) is False  # the run's own deadline still holds
        pacer.deadline = None
        assert pacer.before_request(deadline=10.0) is False
        assert pacer.before_request(deadline=100.0) is True and slept == [30.0]

    def test_no_wait_needed_posts_even_past_the_deadline(self):
        """With no pause pending (first request, or the pause already passed) nothing changes."""
        now = [50.0]
        pacer = Pacer(Tuning(pause=1.0), sleep=lambda s: None, clock=lambda: now[0])
        pacer.deadline = 10.0
        assert pacer.before_request() is True
        pacer.after_request()
        now[0] += 5
        assert pacer.before_request() is True

    def test_request_limit(self):
        pacer = Pacer(Tuning(max_requests=2), sleep=lambda s: None)
        assert not pacer.exhausted
        pacer.after_request()
        pacer.after_request()
        assert pacer.exhausted
        unlimited = Pacer(Tuning(max_requests=0), sleep=lambda s: None)
        for _ in range(5):
            unlimited.after_request()
        assert not unlimited.exhausted


def _submit(*args):
    from seo_suite.management.commands.seo_indexnow import Command

    out, err = StringIO(), StringIO()
    command = Command()
    call_command(command, "submit", *args, stdout=out, stderr=err)
    return command, out.getvalue() + err.getvalue()


class TestSubmitTuning:
    def test_batch_size_and_pause(self, on, sleeps):
        preferences.set_value("INDEXNOW_BATCH_SIZE", 3)
        preferences.set_value("INDEXNOW_REQUEST_PAUSE", 2.5)
        command, _output = _submit(*[f"https://{HOST}/p/{i}" for i in range(7)])
        assert [len(r.body["urlList"]) for r in on.requests] == [3, 3, 1]
        assert len(sleeps) == 2 and all(0 < s <= 2.5 for s in sleeps)
        assert command.exit_code == 0

    def test_max_requests_stops_with_work_left(self, on, sleeps):
        preferences.set_value("INDEXNOW_BATCH_SIZE", 2)
        preferences.set_value("INDEXNOW_MAX_REQUESTS", 2)
        command, output = _submit(*[f"https://{HOST}/p/{i}" for i in range(7)])
        assert [len(r.body["urlList"]) for r in on.requests] == [2, 2]
        assert command.exit_code == 2 and "maximum number of requests" in output

    def test_no_pause_with_zero(self, on, sleeps):
        preferences.set_value("INDEXNOW_BATCH_SIZE", 1)
        preferences.set_value("INDEXNOW_REQUEST_PAUSE", 0)
        _submit(f"https://{HOST}/a", f"https://{HOST}/b")
        assert len(on.requests) == 2 and sleeps == []

    def test_stops_when_the_pause_would_pass_max_seconds(self, on, monkeypatch):
        """Code review: one big sitemap page must not be posted unpaced after --max-seconds."""
        from seo_suite.indexnow.submit import Submitter

        now = [0.0]
        monkeypatch.setattr(tuning_module.time, "monotonic", lambda: now[0])
        monkeypatch.setattr(tuning_module.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
        preferences.set_value("INDEXNOW_BATCH_SIZE", 2)
        preferences.set_value("INDEXNOW_REQUEST_PAUSE", 5)
        submitter = Submitter(indexnow_config())
        submitter.pacer.deadline = 12.0
        submitter.add(f"https://{HOST}/p/{i}" for i in range(20))
        report = submitter.flush()
        assert len(on.requests) == 3  # at 0, 5 and 10 s; the next pause would end at 15 s
        assert report.out_of_time and report.work_left and report.stopped

    def test_unchanged_without_saved_values(self, on, sleeps):
        """Default batches are the protocol maximum, as before the preferences page."""
        _submit(*[f"https://{HOST}/p/{i}" for i in range(10_005)])
        assert [len(r.body["urlList"]) for r in on.requests] == [10_000, 5]


@pytest.mark.skipif(not INDEXNOW_APP, reason="seo_suite.contrib.indexnow is not installed")
class TestSendTuning:
    def _rows(self, count):
        from seo_suite.contrib.indexnow.enqueue import dedupe_key
        from seo_suite.contrib.indexnow.models import PendingUrl

        for i in range(count):
            PendingUrl.objects.create(dedupe_key=dedupe_key("t", str(i), "x"), url=f"https://{HOST}/p{i}/")

    def test_batch_size_pause_and_rows_claimed(self, on, sleeps):
        from seo_suite.contrib.indexnow.sending import send

        preferences.set_value("INDEXNOW_BATCH_SIZE", 2)
        preferences.set_value("INDEXNOW_REQUEST_PAUSE", 3)
        self._rows(5)
        report = send(max_seconds=None)
        assert [len(r.body["urlList"]) for r in on.requests] == [2, 2, 1]
        assert report.batches == 3 and report.exit_code == 0
        assert len(sleeps) == 2

    def test_stops_when_the_pause_would_pass_max_seconds(self, on, monkeypatch):
        """Code review: the queue keeps the pause up to --max-seconds, then stops with work left."""
        from seo_suite.contrib.indexnow.models import PendingUrl
        from seo_suite.contrib.indexnow.sending import Outcome, send

        now = [0.0]
        monkeypatch.setattr(tuning_module.time, "monotonic", lambda: now[0])
        monkeypatch.setattr(tuning_module.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
        preferences.set_value("INDEXNOW_BATCH_SIZE", 2)
        preferences.set_value("INDEXNOW_REQUEST_PAUSE", 5)
        self._rows(5)
        report = send(max_seconds=7)
        assert len(on.requests) == 2  # at 0 and 5 s; the next pause would end at 10 s
        assert report.outcome is Outcome.OUT_OF_TIME and report.work_left and report.exit_code == 2
        assert PendingUrl.objects.count() == 1
        assert PendingUrl.objects.filter(claim_token__isnull=False).count() == 0

    def test_request_limit_with_nothing_left_is_plain_success(self, on, sleeps):
        from seo_suite.contrib.indexnow.sending import Outcome, send

        preferences.set_value("INDEXNOW_BATCH_SIZE", 2)
        preferences.set_value("INDEXNOW_MAX_REQUESTS", 2)
        self._rows(4)
        report = send(max_seconds=None)
        assert len(on.requests) == 2 and report.outcome is Outcome.SENT
        assert not report.work_left and report.exit_code == 0

    def test_max_requests_exit_2(self, on, sleeps):
        from seo_suite.contrib.indexnow.models import PendingUrl
        from seo_suite.contrib.indexnow.sending import Outcome, send

        preferences.set_value("INDEXNOW_BATCH_SIZE", 2)
        preferences.set_value("INDEXNOW_MAX_REQUESTS", 1)
        self._rows(5)
        report = send(max_seconds=None)
        assert len(on.requests) == 1 and report.outcome is Outcome.REQUEST_LIMIT
        assert report.work_left and report.exit_code == 2
        assert PendingUrl.objects.count() == 3
        assert PendingUrl.objects.filter(claim_token__isnull=False).count() == 0

    def test_admin_action_sends_one_request_of_at_most_the_batch_size(self, on, admin_client, sleeps):
        from seo_suite.contrib.indexnow.models import PendingUrl

        preferences.set_value("INDEXNOW_BATCH_SIZE", 2)
        self._rows(5)
        admin_client.post(
            "/admin/seo_suite_indexnow/pendingurl/",
            {"action": "send_one_batch", "_selected_action": [PendingUrl.objects.first().pk]},
            follow=True,
        )
        assert [len(r.body["urlList"]) for r in on.requests] == [2] and sleeps == []

    def test_admin_action_caps_the_pause(self, on, admin_client, monkeypatch):
        """Security review: an admin click is a web request; a long pause must not hold a worker."""
        from seo_suite.contrib.indexnow import admin as indexnow_admin
        from seo_suite.contrib.indexnow.models import PendingUrl

        seen = []

        def fake_send_batch(**kwargs):
            seen.append(kwargs)
            return indexnow_admin.SendReport()

        monkeypatch.setattr(indexnow_admin, "send_batch", fake_send_batch)
        preferences.set_value("INDEXNOW_REQUEST_PAUSE", 30)
        self._rows(1)
        admin_client.post(
            "/admin/seo_suite_indexnow/pendingurl/",
            {"action": "send_one_batch", "_selected_action": [PendingUrl.objects.first().pk]},
        )
        assert seen[0]["report"].pacer.settings.pause == indexnow_admin.ADMIN_MAX_PAUSE
        assert seen[0]["report"].pacer.settings.max_requests == indexnow_admin.ADMIN_MAX_REQUESTS
        assert seen[0]["rows"] == indexnow_admin.ADMIN_ROWS


# -- news sitemap title ------------------------------------------------------------------------------
_SITE = type("S", (), {"domain": "example.com", "name": "example.com"})()


class _Headline(NewsArticle):
    class Meta:
        proxy = True
        app_label = "testapp"

    @property
    def headline(self):
        return f"Headline of {self.slug}"


def _news(**attrs):
    body = {
        "items": lambda self: _Headline.objects.all(),
        "publication_name": "The Example Times",
        "publication_date_field": "published_at",
        **attrs,
    }
    return type("_News", (NewsSitemap,), body)()


def _titles(sitemap):
    urls = sitemap.get_urls(page=1, site=_SITE, protocol="https")
    return [url["news"][0].title for url in urls]


@pytest.fixture
def article(settings):
    settings.SEO_SUITE = {
        **settings.SEO_SUITE,
        "DEFAULTS": {**settings.SEO_SUITE.get("DEFAULTS", {}), "title_suffix": " | The Example Times"},
    }
    return NewsArticle.objects.create(
        title="Rain in Spain", slug="rain", published_at=timezone.now() - datetime.timedelta(hours=1)
    )


def _old_news_title(self, item):
    """``NewsSitemap.news_title`` as F15 shipped it (before the title source preference)."""
    metadata = self.seo_metadata(item)
    title = getattr(metadata, "title", None) if metadata is not None else None
    return title if isinstance(title, str) and title.strip() else str(item)


@contextlib.contextmanager
def _listed(*names):
    """``news_title_fields`` of every news sitemap (on the base class) for the block."""
    saved = NewsSitemap.__dict__.get("news_title_fields")
    NewsSitemap.news_title_fields = names
    try:
        yield
    finally:
        NewsSitemap.news_title_fields = saved


class TestNewsTitle:
    def test_default_has_no_site_suffix(self, article, monkeypatch):
        """Regression: the F15 default is the SEO title without the suffix (Google's rule)."""
        from seo_suite.metadata import SeoMetadata

        monkeypatch.setattr(
            NewsArticle, "get_seo_metadata", lambda self, context=None: SeoMetadata.partial(title="SEO title"),
            raising=False,
        )  # fmt: skip
        assert _titles(_news()) == ["SEO title"]

    def test_full_title(self, article, monkeypatch):
        from seo_suite.metadata import SeoMetadata

        monkeypatch.setattr(
            NewsArticle, "get_seo_metadata", lambda self, context=None: SeoMetadata.partial(title="SEO title"),
            raising=False,
        )  # fmt: skip
        preferences.set_value("NEWS_TITLE_SOURCE", "full_title")
        assert _titles(_news()) == ["SEO title | The Example Times"]

    def test_str(self, article):
        preferences.set_value("NEWS_TITLE_SOURCE", "str")
        assert _titles(_news()) == ["Rain in Spain"]

    def test_listed_field(self, article):
        preferences.set_value("NEWS_TITLE_SOURCE", "field")
        with _listed("slug"):
            preferences.set_value("NEWS_TITLE_FIELD", "slug")  # a SlugField is a CharField
            assert _titles(_news(news_title_fields=("slug",))) == ["rain"]

    def test_field_choices_are_the_listed_fields(self):
        with _listed("slug", "title"):
            assert preference_registry.get("NEWS_TITLE_FIELD").choice_values() == ["", "slug", "title"]
        gc.collect()  # sitemap classes made by earlier tests
        assert preference_registry.get("NEWS_TITLE_FIELD").choice_values() == [""]

    def test_unlisted_field_refused_on_save(self, article):
        """Security review: only fields a developer listed can be picked (admin or API)."""
        with pytest.raises(ValidationError):
            preferences.set_value("NEWS_TITLE_FIELD", "title")
        assert not Preference.objects.exists()

    def test_unlisted_field_in_settings_is_never_read(self, article, settings, caplog):
        settings.SEO_SUITE = {**settings.SEO_SUITE, "NEWS_TITLE_SOURCE": "field", "NEWS_TITLE_FIELD": "slug"}
        assert _titles(_news()) == ["Rain in Spain"]  # the SEO title path, then str(item); never "rain"
        assert "not in news_title_fields" in caplog.text

    def test_stale_row_for_an_unlisted_field_is_never_read(self, article, caplog):
        """A row saved while the field was listed, read after it was removed from the list."""
        gc.collect()  # sitemap classes made by earlier tests (they may list "slug")
        preferences.set_value("NEWS_TITLE_SOURCE", "field")
        Preference.objects.create(key="NEWS_TITLE_FIELD", value='"slug"')  # as if listed back then
        assert _titles(_news()) == ["Rain in Spain"]
        assert "NEWS_TITLE_FIELD" in caplog.text

    def test_field_listed_on_another_sitemap_only_is_not_read(self, article):
        """The list is per sitemap class: a field allowed for one news sitemap is not for another."""
        preferences.set_value("NEWS_TITLE_SOURCE", "field")
        other = type("_Other", (NewsSitemap,), {"news_title_fields": ("slug",)})
        try:
            preferences.set_value("NEWS_TITLE_FIELD", "slug")
            assert _titles(_news()) == ["Rain in Spain"]
            assert _titles(_news(news_title_fields=("slug",))) == ["rain"]
        finally:
            del other

    @pytest.mark.parametrize(
        "field", ["missing", "get_absolute_url", "pk", "id", "published_at", "headline", "objects"]
    )
    def test_listed_but_unusable_falls_back(self, article, field):
        """Even a listed name is read only as a concrete text field (defence in depth)."""
        preferences.set_value("NEWS_TITLE_SOURCE", "field")
        with _listed(field):
            preferences.set_value("NEWS_TITLE_FIELD", field)
            assert _titles(_news()) == ["Rain in Spain"]  # no SEO title: str(item)

    def test_property_is_never_run(self, article):
        """Security review: a property (side effects, queries, private data) is not a field and is not read."""
        preferences.set_value("NEWS_TITLE_SOURCE", "field")
        with _listed("boom"):
            preferences.set_value("NEWS_TITLE_FIELD", "boom")
            sitemap = _news(items=lambda self: [_Boom.objects.get()])
            assert _titles(sitemap) == ["Rain in Spain"]

    def test_item_that_is_not_a_model_instance(self):
        from seo_suite.sitemaps.news import _field_title

        item = type("Item", (), {"title": "plain attribute"})()
        assert _field_title(item, "title") is None

    def test_hook_wins(self, article):
        preferences.set_value("NEWS_TITLE_SOURCE", "str")
        assert _titles(_news(news_title=lambda self, item: "Hook")) == ["Hook"]

    def test_settings_value_used_without_row(self, article, settings):
        settings.SEO_SUITE = {**settings.SEO_SUITE, "NEWS_TITLE_SOURCE": "field", "NEWS_TITLE_FIELD": "slug"}
        with _listed("slug"):
            assert _titles(_news()) == ["rain"]

    def test_install_changes_nothing(self, article, monkeypatch, django_capture_on_commit_callbacks):
        """Item 19: with no saved row the news file is byte-identical to F15's; also after a reset."""
        sitemap = _news()
        now = render_section_page(sitemap, 1, _SITE, "https").content
        monkeypatch.setattr(NewsSitemap, "news_title", _old_news_title)
        before = render_section_page(_news(), 1, _SITE, "https").content
        monkeypatch.undo()
        assert now == before
        with django_capture_on_commit_callbacks(execute=True):
            preferences.set_value("NEWS_TITLE_SOURCE", "str")
            preferences.clear_value("NEWS_TITLE_SOURCE")
        assert render_section_page(_news(), 1, _SITE, "https").content == before


class _Boom(NewsArticle):
    class Meta:
        proxy = True
        app_label = "testapp"

    @property
    def boom(self):
        raise RuntimeError("property bug")
