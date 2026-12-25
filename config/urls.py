import logging

from allauth.account import views as allauth_views
from django.conf import settings
from django.contrib import admin
from django.contrib.auth.decorators import login_required
from django.contrib.sitemaps.views import sitemap
from django.db import DatabaseError, connection
from django.http import HttpResponse
from django.urls import include, path, re_path
from django.views.decorators.cache import cache_control, never_cache
from markdownx.views import MarkdownifyView

from accounts.views import ClaimCodeView, ClaimRegisterView, RateLimitedLoginView
from config.pwa import manifest_view, offline_view, service_worker_view
from events.sitemaps import sitemaps

logger = logging.getLogger(__name__)


def health(request):
    return HttpResponse("ok")


@never_cache
def health_db(request):
    """Deep health check for the external uptime monitor: also queries the DB.

    Railway's deploy healthcheck stays on the shallow /health/, so a database
    blip can't block deploying a fix.
    """
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
    except DatabaseError:
        logger.exception("Database health check failed")
        return HttpResponse("database unavailable", status=503)
    return HttpResponse("ok")


@cache_control(max_age=86400)
def robots_txt(request):
    sitemap_url = request.build_absolute_uri("/sitemap.xml")
    # Publisher profiles (/accounts/publishers/) are public and indexable, so the
    # /accounts/ rules below target only the private/auth paths.
    lines = [
        "User-agent: *",
        "Disallow: /accounts/login/",
        "Disallow: /accounts/logout/",
        "Disallow: /accounts/password-reset/",
        "Disallow: /accounts/change-password/",
        "Disallow: /accounts/delete/",
        "Disallow: /accounts/profile/",
        "Disallow: /accounts/invites/",
        "Disallow: /accounts/email-verified/",
        "Disallow: /accounts/resend-verification/",
        "Disallow: /admin/",
        "Disallow: /claim/",
        "Disallow: /markdownx/",
        "Disallow: /events/submit/",
        "Disallow: /stats/",
        "",
        f"Sitemap: {sitemap_url}",
    ]
    return HttpResponse("\n".join(lines), content_type="text/plain")


urlpatterns = [
    path("health/", health, name="health"),
    path("health/db/", health_db, name="health_db"),
    # PWA: manifest + service worker must be served from the origin root so
    # the SW scope covers the whole site.
    path("manifest.webmanifest", manifest_view, name="pwa_manifest"),
    path("service-worker.js", service_worker_view, name="pwa_service_worker"),
    path("offline/", offline_view, name="pwa_offline"),
    path("robots.txt", robots_txt, name="robots_txt"),
    path(
        "sitemap.xml",
        sitemap,
        {"sitemaps": sitemaps},
        name="django.contrib.sitemaps.views.sitemap",
    ),
    path("admin/", admin.site.urls),
    # Claim flow at top-level /claim/
    path("claim/", ClaimCodeView.as_view(), name="claim"),
    path("claim/register/", ClaimRegisterView.as_view(), name="claim_register"),
    # Custom views take priority (login, logout, password-reset have rate limiting).
    path("accounts/", include("accounts.urls")),
    # allauth is used only to verify email addresses, so only its confirmation
    # view is mounted (same path and name as in allauth.account.urls). Do NOT
    # include("allauth.urls"): that exposes allauth's open signup, its email
    # management page (adds a login email with no password check) and an
    # un-rate-limited password reset.
    re_path(
        r"^accounts/confirm-email/(?P<key>[-:\w]+)/$",
        allauth_views.confirm_email,
        name="account_confirm_email",
    ),
    # allauth's views and templates reverse "account_login"; point the name at
    # our rate-limited login (never reached by URL: accounts.urls matches first).
    path("accounts/login/", RateLimitedLoginView.as_view(), name="account_login"),
    # markdownx's default urls.py mounts its views with no auth requirement;
    # wrap the preview view with login_required since only authenticated users
    # can edit markdown content (event descriptions, bios). Its image-upload
    # view is deliberately not mounted: rendered Markdown strips <img>, so
    # uploads would only be unmanaged files in the public media bucket.
    path(
        "markdownx/markdownify/",
        login_required(MarkdownifyView.as_view()),
        name="markdownx_markdownify",
    ),
    path("", include("analytics.urls")),
    path("", include("events.urls")),
]

if settings.DEBUG:
    from django.conf.urls.static import static

    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)

    try:
        import debug_toolbar

        urlpatterns = [path("__debug__/", include(debug_toolbar.urls))] + urlpatterns
    except ImportError:
        pass
