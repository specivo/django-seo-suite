from django.apps import AppConfig


class TestAppConfig(AppConfig):
    name = "tests.testapp"
    label = "testapp"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        from seo_suite.contrib.redirects import register_auto_redirects

        from .models import RegisteredDoc

        register_auto_redirects(RegisteredDoc, fields=("slug",), is_live=lambda doc: doc.public)
