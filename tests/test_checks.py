"""System checks (``manage.py check --tag seo_suite``): one test per message ID."""

import pytest
from django.apps import apps
from django.core import checks
from django.test import override_settings

from seo_suite import checks as seo_checks


def _ids(messages):
    return [message.id for message in messages]


def _fake_seoobject(monkeypatch, *, installed):
    """Pretend ``seo_suite.contrib.seoobject`` is (not) installed, whatever the CI variant."""
    real = apps.is_installed

    def is_installed(name):
        return installed if name == seo_checks._SEOOBJECT_APP else real(name)

    monkeypatch.setattr(apps, "is_installed", is_installed)


def _run():
    return checks.run_checks(tags=[seo_checks.TAG])


class TestValidConfiguration:
    def test_test_settings_produce_no_messages(self, monkeypatch):
        # Runs in every CI variant (sites on, contrib off, extension app on).
        # AI crawler presets: pin "today" to the data review so I030 does not appear a year later.
        from seo_suite import ai_crawlers

        monkeypatch.setattr(ai_crawlers, "_today", lambda: ai_crawlers.presets().reviewed)
        assert _run() == []

    def test_all_checks_registered_under_tag(self):
        registered = checks.registry.registry.get_checks()
        for check in seo_checks.ALL_CHECKS:
            assert check in registered
            assert seo_checks.TAG in check.tags


class TestResolverClass:
    def test_unimportable(self):
        with override_settings(SEO_SUITE={"RESOLVER_CLASS": "nope.Missing"}):
            messages = seo_checks.check_resolver_class()
        assert _ids(messages) == ["seo_suite.E001"]
        assert "nope.Missing" in messages[0].msg
        assert "RESOLVER_CLASS" in messages[0].msg

    def test_not_a_base_resolver(self):
        with override_settings(SEO_SUITE={"RESOLVER_CLASS": "collections.OrderedDict"}):
            assert _ids(seo_checks.check_resolver_class()) == ["seo_suite.E001"]

    def test_valid_subclass(self):
        with override_settings(SEO_SUITE={"RESOLVER_CLASS": "seo_suite.resolver.Resolver"}):
            assert seo_checks.check_resolver_class() == []

    def test_reported_through_run_checks(self):
        with override_settings(SEO_SUITE={"RESOLVER_CLASS": "nope.Missing"}):
            assert "seo_suite.E001" in _ids(_run())


class TestCallables:
    def test_serializer_unimportable(self):
        with override_settings(SEO_SUITE={"JSONLD_SERIALIZER": "nope.serialize"}):
            assert _ids(seo_checks.check_callables()) == ["seo_suite.E002"]

    def test_site_id_resolver_not_callable(self):
        with override_settings(SEO_SUITE={"SITE_ID_RESOLVER": "seo_suite.conf.DEFAULTS"}):
            messages = seo_checks.check_callables()
        assert _ids(messages) == ["seo_suite.E002"]
        assert "SITE_ID_RESOLVER" in messages[0].msg

    def test_site_id_resolver_none_is_fine(self):
        with override_settings(SEO_SUITE={"SITE_ID_RESOLVER": None}):
            assert seo_checks.check_callables() == []


class TestCacheBackend:
    def test_unknown_alias_when_caching(self):
        with override_settings(SEO_SUITE={"CACHE_TTL": 60, "CACHE_BACKEND": "missing"}):
            assert _ids(seo_checks.check_cache_backend()) == ["seo_suite.E003"]

    def test_unknown_alias_when_robots_caching(self):
        with override_settings(SEO_SUITE={"ROBOTS_CACHE_TTL": 60, "CACHE_BACKEND": "missing"}):
            assert _ids(seo_checks.check_cache_backend()) == ["seo_suite.E003"]

    def test_unknown_alias_ignored_without_caching(self):
        with override_settings(SEO_SUITE={"CACHE_TTL": 0, "CACHE_BACKEND": "missing"}):
            assert seo_checks.check_cache_backend() == []

    def test_dummy_cache_warns(self):
        caches = {
            "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
            "dummy": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"},
        }
        with override_settings(CACHES=caches, SEO_SUITE={"CACHE_TTL": 60, "CACHE_BACKEND": "dummy"}):
            assert _ids(seo_checks.check_cache_backend()) == ["seo_suite.W006"]

    def test_real_cache_is_fine(self):
        with override_settings(SEO_SUITE={"CACHE_TTL": 60}):
            assert seo_checks.check_cache_backend() == []


class TestObjectModels:
    @pytest.fixture
    def seoobject_installed(self, monkeypatch):
        _fake_seoobject(monkeypatch, installed=True)

    def test_unknown_model(self, seoobject_installed):
        with override_settings(SEO_SUITE={"OBJECT_MODELS": ["testapp.Page", "testapp.Nope", "badentry"]}):
            messages = seo_checks.check_object_models()
        assert _ids(messages) == ["seo_suite.E004"]
        assert "testapp.Nope" in messages[0].msg
        assert "badentry" in messages[0].msg
        assert "testapp.Page" not in messages[0].msg

    def test_non_integer_primary_key(self, seoobject_installed):
        # sessions.Session uses a CharField primary key.
        with override_settings(SEO_SUITE={"OBJECT_MODELS": ["sessions.Session", "testapp.Page"]}):
            messages = seo_checks.check_object_models()
        assert _ids(messages) == ["seo_suite.W003"]
        assert "sessions.Session" in messages[0].msg

    def test_valid_models(self, seoobject_installed):
        with override_settings(SEO_SUITE={"OBJECT_MODELS": ["testapp.Page", "testapp.category"]}):
            assert seo_checks.check_object_models() == []

    def test_seoobject_not_installed(self, monkeypatch):
        _fake_seoobject(monkeypatch, installed=False)
        with override_settings(SEO_SUITE={"OBJECT_MODELS": ["testapp.Page"]}):
            assert _ids(seo_checks.check_object_models()) == ["seo_suite.W002"]


class TestContentTypes:
    def test_seoobject_without_contenttypes(self, monkeypatch):
        installed = {seo_checks._SEOOBJECT_APP: True, "django.contrib.contenttypes": False}
        monkeypatch.setattr(apps, "is_installed", lambda name: installed.get(name, False))
        assert _ids(seo_checks.check_contenttypes()) == ["seo_suite.E005"]

    def test_both_installed(self, monkeypatch):
        monkeypatch.setattr(apps, "is_installed", lambda name: True)
        assert seo_checks.check_contenttypes() == []


class TestMetadataKeys:
    def test_unknown_defaults_key(self):
        with override_settings(SEO_SUITE={"DEFAULTS": {"titel": "x", "robots": "index"}}):
            messages = seo_checks.check_metadata_keys()
        assert _ids(messages) == ["seo_suite.E006"]
        assert "titel" in messages[0].msg
        assert "robots" not in messages[0].msg

    def test_unknown_site_defaults_key(self):
        with override_settings(SEO_SUITE={"SITE_DEFAULTS": {1: {"descripton": "x"}, None: {"title": "ok"}}}):
            messages = seo_checks.check_metadata_keys()
        assert _ids(messages) == ["seo_suite.E006"]
        assert "descripton" in messages[0].msg

    def test_valid_keys(self):
        with override_settings(SEO_SUITE={"DEFAULTS": {"title_suffix": " | x"}, "SITE_DEFAULTS": {1: {"title": "t"}}}):
            assert seo_checks.check_metadata_keys() == []


class TestContextProcessor:
    def _templates(self, processors):
        return [
            {
                "BACKEND": "django.template.backends.django.DjangoTemplates",
                "APP_DIRS": True,
                "OPTIONS": {"context_processors": processors},
            }
        ]

    def test_missing_processor(self):
        with override_settings(TEMPLATES=self._templates(["django.template.context_processors.request"])):
            messages = seo_checks.check_context_processor()
        assert _ids(messages) == ["seo_suite.W001"]
        assert "SeoViewMixin" in messages[0].hint

    def test_present_processor(self):
        with override_settings(TEMPLATES=self._templates(["seo_suite.context.seo"])):
            assert seo_checks.check_context_processor() == []

    def test_no_django_template_engine(self):
        jinja = [{"BACKEND": "django.template.backends.jinja2.Jinja2", "OPTIONS": {}}]
        with override_settings(TEMPLATES=jinja):
            assert seo_checks.check_context_processor() == []


class TestUnknownSettings:
    def test_typo_key(self):
        with override_settings(SEO_SUITE={"CACHE_TLL": 60, "CACHE_TTL": 0}):
            messages = seo_checks.check_unknown_settings()
        assert _ids(messages) == ["seo_suite.W004"]
        assert "CACHE_TLL" in messages[0].msg


class TestDefaultSchemaProfiles:
    def test_unregistered_key(self):
        with override_settings(SEO_SUITE={"DEFAULT_SCHEMA_PROFILES": ["WebSite", "NoSuchProfile"]}):
            messages = seo_checks.check_default_schema_profiles()
        assert _ids(messages) == ["seo_suite.W005"]
        assert "NoSuchProfile" in messages[0].msg
        assert "WebSite" in messages[0].hint

    def test_registered_keys(self):
        with override_settings(SEO_SUITE={"DEFAULT_SCHEMA_PROFILES": ["WebSite", "Organization"]}):
            assert seo_checks.check_default_schema_profiles() == []


class TestNeverRaises:
    @pytest.mark.parametrize(
        "seo_suite",
        [
            {"OBJECT_MODELS": [None, 5]},
            {"DEFAULT_SCHEMA_PROFILES": [["unhashable"]]},
            {"DEFAULTS": "not a dict", "SITE_DEFAULTS": ["nope"]},
            {"CACHE_TTL": "sixty"},
            {"RESOLVER_CLASS": 42, "JSONLD_SERIALIZER": None},
        ],
    )
    def test_malformed_values(self, seo_suite):
        with override_settings(SEO_SUITE=seo_suite):
            for check in seo_checks.ALL_CHECKS:
                check()


class TestIndexingGuard:
    """E030, W030 (deploy only), W031, W032: the non-production indexing guard."""

    _MIDDLEWARE = ["seo_suite.middleware.RobotsTagMiddleware"]

    @pytest.mark.parametrize(
        "conf",
        [
            {"INDEXING_GUARD": "True"},
            {"INDEXING_GUARD": 1},
            {"INDEXING_GUARD_ROBOTS_TXT": "no"},
            {"INDEXING_GUARD_HOSTS": "staging.example.com"},
            {"INDEXING_GUARD_HOSTS": ["staging.example.com", None]},
            {"INDEXING_GUARD_HOSTS": [""]},
        ],
    )
    def test_wrong_type(self, conf):
        with override_settings(SEO_SUITE=conf):
            assert _ids(seo_checks.check_indexing_guard_types()) == ["seo_suite.E030"]
            assert "seo_suite.E030" in _ids(_run())

    def test_valid_types(self):
        for hosts in (["a.example"], ("a.example",), {"a.example"}, []):
            conf = {"INDEXING_GUARD": True, "INDEXING_GUARD_HOSTS": hosts, "INDEXING_GUARD_ROBOTS_TXT": False}
            with override_settings(SEO_SUITE=conf):
                assert seo_checks.check_indexing_guard_types() == []

    def test_guard_on_warns_only_under_deploy(self):
        with override_settings(SEO_SUITE={"INDEXING_GUARD": True}, MIDDLEWARE=self._MIDDLEWARE):
            assert "seo_suite.W030" not in _ids(_run())
            deploy = checks.run_checks(tags=[seo_checks.TAG], include_deployment_checks=True)
        assert "seo_suite.W030" in _ids(deploy)

    def test_host_mode_no_deploy_warning(self):
        # Host mode runs with the guard on in production by design; unlisted hosts are never blocked.
        conf = {"INDEXING_GUARD": True, "INDEXING_GUARD_HOSTS": ["staging.example.com"]}
        with override_settings(SEO_SUITE=conf, MIDDLEWARE=self._MIDDLEWARE):
            deploy = checks.run_checks(tags=[seo_checks.TAG], include_deployment_checks=True)
        assert "seo_suite.W030" not in _ids(deploy)

    def test_guard_off_no_deploy_warning(self):
        deploy = checks.run_checks(tags=[seo_checks.TAG], include_deployment_checks=True)
        assert "seo_suite.W030" not in _ids(deploy)

    def test_deploy_check_registered(self):
        registered = checks.registry.registry.get_checks(include_deployment_checks=True)
        assert seo_checks.check_indexing_guard_deploy in registered
        assert seo_checks.check_indexing_guard_deploy not in checks.registry.registry.get_checks()

    def test_hosts_without_guard(self):
        with override_settings(SEO_SUITE={"INDEXING_GUARD_HOSTS": ["staging.example.com"]}):
            assert _ids(seo_checks.check_indexing_guard_config()) == ["seo_suite.W031"]

    def test_guard_without_middleware(self):
        with override_settings(SEO_SUITE={"INDEXING_GUARD": True}, MIDDLEWARE=[]):
            assert _ids(seo_checks.check_indexing_guard_config()) == ["seo_suite.W032"]

    def test_guard_with_middleware(self):
        with override_settings(SEO_SUITE={"INDEXING_GUARD": True}, MIDDLEWARE=self._MIDDLEWARE):
            assert seo_checks.check_indexing_guard_config() == []

    def test_middleware_subclass_counts(self):
        middleware = ["tests.test_checks.CustomRobotsTagMiddleware", "nope.Missing"]
        with override_settings(SEO_SUITE={"INDEXING_GUARD": True}, MIDDLEWARE=middleware):
            assert seo_checks.check_indexing_guard_config() == []

    def test_malformed_values_never_raise(self):
        conf = {"INDEXING_GUARD": True, "INDEXING_GUARD_HOSTS": 5, "INDEXING_GUARD_ROBOTS_TXT": None}
        with override_settings(SEO_SUITE=conf, MIDDLEWARE=["nope.Missing"]):
            for check in (*seo_checks.ALL_CHECKS, *seo_checks.DEPLOY_CHECKS):
                check()


def _custom_robots_tag_middleware():
    from seo_suite.middleware import RobotsTagMiddleware

    class CustomRobotsTagMiddleware(RobotsTagMiddleware):
        pass

    return CustomRobotsTagMiddleware


CustomRobotsTagMiddleware = _custom_robots_tag_middleware()


# --- purging tables that grow (E010, E011, W010) ---


class TestPurgeSettings:
    @pytest.mark.parametrize(
        "settings",
        [
            {"PURGE_BATCH_SIZE": 0},
            {"PURGE_BATCH_SIZE": "500"},
            {"PURGE_BATCH_SIZE": True},
            {"PURGE_SLEEP": -0.1},
            {"PURGE_SLEEP": "0.1"},
            {"PURGE_ADMIN_MAX_SECONDS": 0},
            {"PURGE_ADMIN_MAX_SECONDS": None},
        ],
    )
    def test_bad_values(self, settings):
        with override_settings(SEO_SUITE=settings):
            messages = seo_checks.check_purge_settings()
        assert _ids(messages) == ["seo_suite.E010"]
        assert next(iter(settings)) in messages[0].msg

    @pytest.mark.parametrize(
        "settings",
        [{}, {"PURGE_BATCH_SIZE": 2000, "PURGE_SLEEP": 0, "PURGE_ADMIN_MAX_SECONDS": 2.5}, {"PURGE_SLEEP": None}],
    )
    def test_good_values(self, settings):
        with override_settings(SEO_SUITE=settings):
            assert seo_checks.check_purge_settings() == []


class TestPurgeTargets:
    @pytest.fixture
    def register(self):
        from seo_suite.maintenance import PurgeTarget, purge_registry

        def register(**kwargs):
            from tests.testapp.models import PerfRecord

            return purge_registry.register(PurgeTarget("log", PerfRecord, **kwargs))

        return register

    def test_no_targets_no_messages(self):
        assert seo_checks.check_purge_targets() == []

    @pytest.mark.parametrize("kwargs", [{"retention": 30}, {"row_cap": 50_000}, {"retention": 7, "row_cap": 10}])
    def test_bounded_target(self, register, kwargs):
        register(age_field="last_seen", **kwargs)
        assert seo_checks.check_purge_targets() == []

    @pytest.mark.parametrize("kwargs", [{}, {"retention": 0}, {"retention": "UNSET_KEY", "row_cap": None}])
    def test_unbounded_target_warns(self, register, kwargs):
        register(age_field="last_seen", **kwargs)
        messages = seo_checks.check_purge_targets()
        assert _ids(messages) == ["seo_suite.W010"]
        assert "'log'" in messages[0].msg

    def test_retention_from_a_setting(self, register):
        register(age_field="last_seen", retention="LOG_DAYS")
        with override_settings(SEO_SUITE={"LOG_DAYS": "30"}):
            assert _ids(seo_checks.check_purge_targets()) == ["seo_suite.E011"]
        with override_settings(SEO_SUITE={"LOG_DAYS": 30}):
            assert seo_checks.check_purge_targets() == []

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"age_field": "last_seen", "retention": -1},
            {"age_field": "last_seen", "row_cap": 2.5},
            {"age_field": "path", "retention": 3},
            {"age_field": "missing", "retention": 3},
            {"age_field": "last_seen", "retention": lambda: 1 / 0},
        ],
    )
    def test_unusable_target_is_an_error(self, register, kwargs):
        register(**kwargs)
        assert _ids(seo_checks.check_purge_targets()) == ["seo_suite.E011"]

    def test_reported_through_run_checks(self, register):
        register()
        assert "seo_suite.W010" in _ids(_run())


class TestPurgeAgeFieldIndex:
    def test_unindexed_age_field_warns(self):
        from seo_suite.maintenance import PurgeTarget, purge_registry
        from tests.testapp.models import PerfRecord

        purge_registry.register(PurgeTarget("log", PerfRecord, age_field="first_seen", retention=30))
        messages = seo_checks.check_purge_targets()
        assert _ids(messages) == ["seo_suite.W011"]
        assert "first_seen" in messages[0].msg

    def test_indexed_age_field(self):
        from seo_suite.maintenance import PurgeTarget, purge_registry
        from tests.testapp.models import PurgeEvent

        purge_registry.register(PurgeTarget("events", PurgeEvent, age_field="day", row_cap=10))
        assert seo_checks.check_purge_targets() == []
