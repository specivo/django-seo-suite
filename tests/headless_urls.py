"""URLconf for tests/test_headless.py: the headless view and target views with and without the hook."""

from django.conf.urls.i18n import i18n_patterns
from django.contrib import admin
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.urls import path, re_path
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.generic import DetailView, TemplateView

from seo_suite.headless import SeoMetadataView
from seo_suite.mixins import SeoViewMixin
from tests.testapp.models import Page, Post

#: What the hooks saw, for the assertions (reset by the tests).
SEEN: dict = {}


class _NoDispatch:
    def dispatch(self, request, *args, **kwargs):
        SEEN["dispatch"] = True
        raise AssertionError("the headless view must never call dispatch()")


class PageDetail(_NoDispatch, SeoViewMixin, DetailView):
    model = Page
    seo_title = "View title"

    def get_seo_headless_object(self, request, **kwargs):
        SEEN["user_authenticated"] = getattr(getattr(request, "user", None), "is_authenticated", None)
        SEEN["cookies"] = dict(request.COOKIES)
        SEEN["authorization"] = request.META.get("HTTP_AUTHORIZATION")
        SEEN["header_authorization"] = request.headers.get("Authorization")
        SEEN["header_cookie"] = request.headers.get("Cookie")
        SEEN["session_keys"] = list(request.session.keys()) if hasattr(request, "session") else None
        SEEN["get"] = request.GET.dict()
        SEEN["language_code"] = getattr(request, "LANGUAGE_CODE", None)
        SEEN["api_key"] = request.headers.get("X-Api-Key")
        SEEN["tenant"] = getattr(request, "tenant", None)
        SEEN["path"] = request.path
        SEEN["setup_kwargs"] = dict(self.kwargs)
        page = Page.objects.filter(slug=kwargs["slug"]).first()
        if page is None or page.title.startswith("Draft"):
            return None  # drafts are not public
        return page


class PostDetail(_NoDispatch, SeoViewMixin, DetailView):
    model = Post

    def get_seo_headless_object(self, request, **kwargs):
        return get_object_or_404(Post.objects.select_related("author"), slug=kwargs["slug"])


class BrokenDetail(_NoDispatch, SeoViewMixin, DetailView):
    model = Page

    def get_seo_headless_object(self, request, **kwargs):
        raise RuntimeError("bug in the hook")


class PositionalDetail(_NoDispatch, SeoViewMixin, DetailView):
    model = Page

    def get_seo_headless_object(self, request, *args, **kwargs):
        SEEN["args"] = args
        return Page.objects.filter(slug=args[0]).first()


class MembersDetail(LoginRequiredMixin, PageDetail):
    """A protected subclass that inherits the public base view's hook."""


class OptInMembersDetail(LoginRequiredMixin, PageDetail):
    seo_headless_public = True


@method_decorator(never_cache, name="dispatch")
class NeverCacheDetail(PageDetail):
    pass


class NeverCacheOptIn(NeverCacheDetail):
    seo_headless_public = True


class AsyncHookDetail(PageDetail):
    async def get_seo_headless_object(self, request, **kwargs):
        return None


class PlainView(_NoDispatch, SeoViewMixin, TemplateView):
    template_name = "unused.html"
    seo_title = "Not used without a hook"
    seo_headless_public = True


class PrivatePlainView(_NoDispatch, SeoViewMixin, TemplateView):
    """No hook and no opt-in: never answered, not even partially."""

    template_name = "unused.html"


def fbv(request):
    return HttpResponse("ok")


fbv.seo_headless_public = True


def private_fbv(request):
    return HttpResponse("ok")


def _login_not_required(view):
    """Django's ``login_not_required`` (5.1+), or the attribute it sets."""
    try:
        from django.contrib.auth.decorators import login_not_required
    except ImportError:
        view.login_required = False
        return view
    return login_not_required(view)


class OpenDetail(PageDetail):
    pass


@_login_not_required
def open_fbv(request):
    return HttpResponse("ok")


open_fbv.seo_headless_public = True


urlpatterns = [
    path("admin/", admin.site.urls),
    # The test API answers partially; api/seo-strict/ keeps the default (no partial answers).
    path("api/seo/", SeoMetadataView.as_view(partial=True), name="seo_data"),
    path("api/seo-cached/", SeoMetadataView.as_view(max_age=60, partial=True)),
    path("pages/<slug:slug>/", PageDetail.as_view()),
    path("posts/<slug:slug>/", PostDetail.as_view()),
    path("plain/", PlainView.as_view()),
    path("fbv/", fbv),
    path("private-plain/", PrivatePlainView.as_view()),
    path("private-fbv/", private_fbv),
    path("open/<slug:slug>/", _login_not_required(OpenDetail.as_view())),
    path("open-fbv/", open_fbv),
    path("broken/<slug:slug>/", BrokenDetail.as_view()),
    path("members/<slug:slug>/", MembersDetail.as_view()),
    path("members-public/<slug:slug>/", OptInMembersDetail.as_view()),
    path("decorated/<slug:slug>/", login_required(PageDetail.as_view())),
    path("decorated-optin/<slug:slug>/", login_required(OptInMembersDetail.as_view())),
    path("never-cache/<slug:slug>/", NeverCacheDetail.as_view()),
    path("never-cache-optin/<slug:slug>/", NeverCacheOptIn.as_view()),
    path("async-hook/<slug:slug>/", AsyncHookDetail.as_view()),
    path("api/seo-strict/", SeoMetadataView.as_view()),
    path("api/seo-open/", _login_not_required(SeoMetadataView.as_view(partial=True))),
    re_path(r"^positional/([\w-]+)/$", PositionalDetail.as_view()),
]

urlpatterns += i18n_patterns(
    path("local/", PlainView.as_view()),
)
