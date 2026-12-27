import sys as _sys
from pathlib import Path

import environ
from django.utils.csp import CSP

BASE_DIR = Path(__file__).resolve().parent.parent

env = environ.Env(DEBUG=(bool, False))
environ.Env.read_env(BASE_DIR / ".env", overwrite=False)

_secret_key = env("SECRET_KEY", default="django-insecure-dev-key-change-in-production")
# Guard against deploying with the known-insecure dev key. Skipped during pytest
# runs because pytest is already in sys.modules when settings are loaded, and
# during build-time management commands (collectstatic, migrate, etc).
_build_time_commands = {"collectstatic", "migrate", "makemigrations"}
_is_build_command = any(cmd in _sys.argv for cmd in _build_time_commands)
if (
    not env("DEBUG")
    and "pytest" not in _sys.modules
    and not _is_build_command
    and _secret_key.startswith("django-insecure-")
):
    from django.core.exceptions import ImproperlyConfigured

    raise ImproperlyConfigured(
        "SECRET_KEY must be set to a secure random value in production. "
        'Generate one with: python -c "import secrets; print(secrets.token_hex(50))"'
    )
SECRET_KEY = _secret_key
DEBUG = env("DEBUG")
ALLOWED_HOSTS = env.list("ALLOWED_HOSTS", default=[])

# Railway: automatically trust the Railway-assigned public domain and internal healthcheck host
_railway_domain = env("RAILWAY_PUBLIC_DOMAIN", default=None)
if _railway_domain and _railway_domain not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append(_railway_domain)
if "healthcheck.railway.app" not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append("healthcheck.railway.app")

CSRF_TRUSTED_ORIGINS = env.list("CSRF_TRUSTED_ORIGINS", default=[])
if _railway_domain:
    _railway_origin = f"https://{_railway_domain}"
    if _railway_origin not in CSRF_TRUSTED_ORIGINS:
        CSRF_TRUSTED_ORIGINS.append(_railway_origin)

# Application definition

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.sites",
    "django.contrib.sitemaps",
    # Third-party
    "anymail",
    "axes",
    "markdownx",
    "allauth",
    "allauth.account",
    # Local
    "accounts",
    "events",
    "analytics",
]

SITE_ID = 1
SITE_DOMAIN = env("SITE_DOMAIN", default="pleskal.dk")
SITE_NAME = env("SITE_NAME", default="pleskal")

MAX_UPCOMING_EVENTS_PER_USER = env.int("MAX_UPCOMING_EVENTS_PER_USER", default=220)
# Cap on the upcoming dates of one recurring event (events.recurrence); rules
# that produce more are cut off, with a notice in the form.
MAX_UPCOMING_OCCURRENCES_PER_SERIES = env.int(
    "MAX_UPCOMING_OCCURRENCES_PER_SERIES", default=110
)
CLAIM_CODES_PER_BATCH = env.int("CLAIM_CODES_PER_BATCH", default=3)
# Seconds a CDN may cache anonymous HTML pages (config.middleware.
# EdgeCacheAnonymousMiddleware); 0 sends no shared-cache headers at all.
EDGE_CACHE_SECONDS = env.int("EDGE_CACHE_SECONDS", default=0)
CLAIM_CODE_EXPIRY_DAYS = env.int("CLAIM_CODE_EXPIRY_DAYS", default=30)

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    # Above sessions/CSRF/messages so it sees the cookies they set.
    "config.middleware.EdgeCacheAnonymousMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "config.middleware.NoStoreForAuthenticatedMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "axes.middleware.AxesMiddleware",
    "allauth.account.middleware.AccountMiddleware",
    # Cookieless, aggregate-only page-view counting (see analytics/).
    "analytics.middleware.AnalyticsMiddleware",
    "django.middleware.csp.ContentSecurityPolicyMiddleware",
    # After (inside) the CSP middleware, so it picks the policy before the CSP
    # middleware writes the header.
    "config.middleware.AuthenticatedCSPMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "django.template.context_processors.csp",
                "events.context_processors.site_origin",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

# Database

DATABASES = {"default": env.db(default="sqlite:///db.sqlite3")}
# Reuse each worker's connection across requests instead of opening a new one
# (TCP + Postgres auth + backend startup) on every request. Health checks
# discard a connection the server has dropped (e.g. after a Postgres restart)
# before the request uses it.
DATABASES["default"]["CONN_MAX_AGE"] = env.int("CONN_MAX_AGE", default=600)
DATABASES["default"]["CONN_HEALTH_CHECKS"] = True

# Auth

AUTH_USER_MODEL = "accounts.User"

AUTHENTICATION_BACKENDS = [
    "axes.backends.AxesStandaloneBackend",
    "allauth.account.auth_backends.AuthenticationBackend",
]

LOGIN_URL = "/accounts/login/"
LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = "/"

PASSWORD_PEPPER = env("PASSWORD_PEPPER", default="")

PASSWORD_HASHERS = [
    "accounts.hashers.HmacPepperedArgon2PasswordHasher",
]

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation."
        "UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
    {
        "NAME": "accounts.validators.ZxcvbnPasswordValidator",
        "OPTIONS": {"min_score": 2},
    },
]

# Internationalization

LANGUAGE_CODE = "en-us"
TIME_ZONE = "Europe/Copenhagen"
USE_I18N = True
USE_TZ = True

# Static files

STATIC_URL = "static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"
if DEBUG:
    STORAGES = {
        "default": {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
        },
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
        },
    }
else:
    STORAGES = {
        "default": {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
        },
        "staticfiles": {
            "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
        },
    }

# Media files

MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

# Image processing settings

MAX_IMAGE_SIZE_BYTES = 10 * 1024 * 1024  # 10 MB
MAX_IMAGE_DIMENSION = 1200  # px, applied to both axes
# Upper bound on decoded pixels (JPEGs are measured after draft downscaling),
# which caps processing memory per upload. 50 MP admits 48 MP phone photos.
MAX_IMAGE_PIXELS = 50_000_000
IMAGE_WEBP_QUALITY = 70

# Event settings

# Past events, counted from when they end (or start, when there is no end time).
# Scraped events are only a copy of the source's own listing, so they are
# deleted after SCRAPED_EVENT_RETENTION_DAYS by `purge_expired_events` (run at
# the end of run_scrapers). User-published events are pleskal's own archive and
# are never deleted; they only drop out of the event list after
# USER_EVENT_HIDE_AFTER_DAYS (their detail pages stay reachable).
SCRAPED_EVENT_RETENTION_DAYS = env.int("SCRAPED_EVENT_RETENTION_DAYS", default=90)
USER_EVENT_HIDE_AFTER_DAYS = env.int("USER_EVENT_HIDE_AFTER_DAYS", default=730)

# Geocoding (OpenStreetMap / Nominatim)
# Defaults to disabled in DEBUG so local dev never hits Nominatim unexpectedly.
GEOCODING_ENABLED = env.bool("GEOCODING_ENABLED", default=not DEBUG)
GEOCODING_USER_AGENT = env.str(
    "GEOCODING_USER_AGENT",
    default="pleskal/1.0 (https://pleskal.dk; hello.pleskal@proton.me)",
)

# Offline Danish → English translation of scraped event descriptions (see
# events/translation.py). The model is baked into the Docker image at
# TRANSLATION_MODEL_DIR; locally, fetch it with `manage.py
# download_translation_model`. Disabled in DEBUG by default, like geocoding.
TRANSLATION_ENABLED = env.bool("TRANSLATION_ENABLED", default=not DEBUG)
TRANSLATION_MODEL_DIR = env.str(
    "TRANSLATION_MODEL_DIR", default=str(BASE_DIR / "models" / "translate-da_en")
)
# Minimum lingua confidence for a paragraph's language to count as detected.
TRANSLATION_MIN_CONFIDENCE = env.float("TRANSLATION_MIN_CONFIDENCE", default=0.9)

# Server-side, cookieless analytics (analytics/middleware.py). Staff can view
# the numbers at /stats/; the weekly digest emails a summary to ADMINS.
ANALYTICS_ENABLED = env.bool("ANALYTICS_ENABLED", default=True)
# Daily counters (searches included) older than this are deleted by
# `purge_old_stats`, run at the end of run_scrapers. The dashboard's longest
# period is 365 days, and the privacy page says a year.
ANALYTICS_RETENTION_DAYS = env.int("ANALYTICS_RETENTION_DAYS", default=365)

# Cloudflare R2 storage (production)
if env("R2_BUCKET_NAME", default=None):
    STORAGES["default"] = {
        "BACKEND": "storages.backends.s3boto3.S3Boto3Storage",
    }
    AWS_ACCESS_KEY_ID = env("R2_ACCESS_KEY")
    AWS_SECRET_ACCESS_KEY = env("R2_SECRET_KEY")
    AWS_STORAGE_BUCKET_NAME = env("R2_BUCKET_NAME")
    AWS_S3_ENDPOINT_URL = env("R2_ENDPOINT_URL")
    AWS_S3_CUSTOM_DOMAIN = env("CDN_DOMAIN", default=None)
    AWS_DEFAULT_ACL = None
    AWS_QUERYSTRING_AUTH = False
    AWS_S3_FILE_OVERWRITE = False
    AWS_S3_OBJECT_PARAMETERS = {"CacheControl": "max-age=31536000"}

# Content Security Policy
#
# Served by Django's built-in ContentSecurityPolicyMiddleware. Directive order
# here is the order they appear in the header.
#
# script-src has no 'unsafe-inline'/'unsafe-hashes': inline <script> blocks and
# onclick=/onchange=-style attributes are blocked outright, so JS belongs in
# static/js/*.js loaded with {% static %}. config/tests/test_csp_inline.py
# guards against reintroducing them.
#
# style-src keeps 'unsafe-inline' because the templates carry a large number of
# inline style="..." attributes plus the colour-token <style> block in
# base.html (the rest of the design system is static/css/site.css). Dropping
# it requires moving those into stylesheets first.

_KOFI_HOST = "https://storage.ko-fi.com"

_img_src = [CSP.SELF, "data:", _KOFI_HOST]
if _r2_domain := globals().get("AWS_S3_CUSTOM_DOMAIN"):
    _img_src.append(f"https://{_r2_domain}")

SECURE_CSP = {
    "default-src": [CSP.SELF],
    "script-src": [CSP.SELF, _KOFI_HOST],
    "style-src": [CSP.SELF, CSP.UNSAFE_INLINE, _KOFI_HOST],
    "img-src": _img_src,
    "font-src": [CSP.SELF],
    "connect-src": [CSP.SELF, _KOFI_HOST, "https://ko-fi.com"],
    "frame-ancestors": [CSP.NONE],
    "frame-src": ["https://www.openstreetmap.org", "https://ko-fi.com"],
    "base-uri": [CSP.SELF],
    "form-action": [CSP.SELF],
}

# Logged-in pages don't load the Ko-fi widget (templates/base.html), so their
# policy drops every Ko-fi source: a script injected into a page carrying a
# user's session and CSRF token can't be pulled from storage.ko-fi.com.
# Applied by config.middleware.AuthenticatedCSPMiddleware.
SECURE_CSP_AUTHENTICATED = {
    directive: [s for s in sources if s not in (_KOFI_HOST, "https://ko-fi.com")]
    for directive, sources in SECURE_CSP.items()
}

# The custom CSP middleware this replaced also set Referrer-Policy on every
# response; SecurityMiddleware owns that header, so keep the same value.
SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"

# Email

DEFAULT_FROM_EMAIL = env(
    "DEFAULT_FROM_EMAIL", default="pleskal <noreply@contact.pleskal.dk>"
)
SERVER_EMAIL = env("SERVER_EMAIL", default="pleskal <noreply@contact.pleskal.dk>")

# ADMINS receives server error emails and new-user signup notifications.
# Format: comma-separated email addresses, e.g.:
#   ADMINS=admin1@example.com,admin2@example.com
_admins_raw = env("ADMINS", default="")
ADMINS = [addr.strip() for addr in _admins_raw.split(",") if addr.strip()]

_resend_api_key = env("RESEND_API_KEY", default=None)
RESEND_API_KEY = _resend_api_key
RESEND_SEGMENT_ID = env("RESEND_SEGMENT_ID", default=None)
if _resend_api_key:
    # Use Resend via django-anymail whenever an API key is present (dev or prod).
    EMAIL_BACKEND = "anymail.backends.resend.EmailBackend"
    ANYMAIL = {"RESEND_API_KEY": _resend_api_key}
elif DEBUG:
    # Emails print to the terminal — no external service needed.
    EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"
else:
    # Production fallback: use console backend if RESEND_API_KEY not set
    # (e.g. during collectstatic in CI). Actual email sending requires the key.
    EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"

# django-allauth

ACCOUNT_LOGIN_METHODS = {"email"}
ACCOUNT_SIGNUP_FIELDS = ["email*", "password1*", "password2*"]
ACCOUNT_USER_MODEL_USERNAME_FIELD = None
ACCOUNT_EMAIL_VERIFICATION = "mandatory"
ACCOUNT_UNIQUE_EMAIL = True
ACCOUNT_PREVENT_ENUMERATION = True
# Registration is invite-only (claim-code flow); the adapter keeps allauth's
# own signup closed. config/urls.py also mounts only allauth's confirm-email
# view, so its signup, email-management and password views aren't reachable.
ACCOUNT_ADAPTER = "accounts.adapter.ClosedSignupAccountAdapter"
# Auto-confirm email on GET (no extra button click required).
ACCOUNT_CONFIRM_EMAIL_ON_GET = True
ACCOUNT_EMAIL_CONFIRMATION_ANONYMOUS_REDIRECT_URL = "/accounts/email-verified/"
# When a user confirms a newly-added email address, replace their existing
# primary email with it (rather than only setting it primary if none exists).
# Required for EditProfileView's email-change flow to take effect on confirm.
ACCOUNT_CHANGE_EMAIL = True

# django-axes (brute-force protection)

AXES_FAILURE_LIMIT = 5
AXES_COOLOFF_TIME = 0.5  # 30 minutes in hours
# Lock out the (username, IP) pair rather than the IP alone, so failed logins
# against one account can't lock every other user on a shared network out of
# theirs. Password spraying across many accounts from one IP is still capped by
# the per-IP login rate limit (RateLimitedLoginView).
AXES_LOCKOUT_PARAMETERS = [["username", "ip_address"]]
# The login form posts the email as "username" (Django's AuthenticationForm);
# axes would otherwise look for USERNAME_FIELD ("email") and see no username.
AXES_USERNAME_CALLABLE = "config.ratelimit.get_login_username"
# Behind Railway's proxy REMOTE_ADDR is the proxy's address, shared by every
# visitor; resolve the client IP the same way the rate limiter does.
AXES_CLIENT_IP_CALLABLE = "config.ratelimit.get_client_ip"
AXES_RESET_ON_SUCCESS = True
# Lockouts only need the failed attempts (AccessAttempt, dropped after the
# cool-off). axes' AccessLog would otherwise keep the email, IP address and
# browser of every *successful* login forever, with no retention.
AXES_DISABLE_ACCESS_LOG = True

# Cache
#
# Production uses the database cache so rate-limit counters (config/ratelimit.py)
# and geocoding results (events/geocoding.py) are shared across gunicorn workers
# and the cron services, and survive deploys. The table is created by
# `createcachetable` in web-service's pre-deploy command. Dev and tests keep the
# default per-process in-memory cache (no table needed).

if DEBUG or "pytest" in _sys.modules:
    CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
else:
    CACHES = {
        "default": {
            "BACKEND": "config.cache.DatabaseCache",
            "LOCATION": "django_cache",
            # Default MAX_ENTRIES (300) is too tight for rl:* + geocode:* keys.
            "OPTIONS": {"MAX_ENTRIES": 5000},
        }
    }

# Sentry

SENTRY_DSN = env("SENTRY_DSN", default="")
SENTRY_ENVIRONMENT = env("SENTRY_ENVIRONMENT", default="")
APP_VERSION = env("APP_VERSION", default="")
if SENTRY_DSN:
    import logging

    import sentry_sdk
    from sentry_sdk.integrations.django import DjangoIntegration
    from sentry_sdk.integrations.logging import LoggingIntegration

    # Network-identifying headers and query params to filter, on top
    # of the SDK's built-in denylist (auth, token, password, session, csrf...).
    _SENTRY_PII_TERMS = ["forwarded", "-ip", "remote-", "via", "-user"]

    sentry_sdk.init(
        dsn=SENTRY_DSN,
        integrations=[
            # cache_spans: on by default since sentry-sdk 3; every rate-limit
            # and analytics cache hit would become a span.
            DjangoIntegration(middleware_spans=True, cache_spans=False),
            # No longer auto-enabled in sentry-sdk 3: keep 2.x behaviour of
            # turning ERROR logs into events and INFO logs into breadcrumbs,
            # without sending Sentry logs.
            LoggingIntegration(
                level=None, breadcrumb_level=logging.INFO, event_level=logging.ERROR
            ),
        ],
        traces_sample_rate=0.2,
        # sentry-sdk 3 replaced send_default_pii with data_collection, whose
        # defaults collect more (user identity, request bodies, more headers
        # and cookies, unscrubbed frame locals). This restores the 2.x
        # send_default_pii=False behaviour, per the SDK's migration guide.
        data_collection={
            "user_info": False,
            "http_bodies": [],
            "graphql": {"document": False, "variables": False},
            "gen_ai": {"inputs": False, "outputs": False},
            "mcp": {"inputs": False, "outputs": False},
            "database_query_data": False,
            "queues": False,
            "http_headers": {
                "request": {"mode": "denylist", "terms": _SENTRY_PII_TERMS}
            },
            # 2.x sent no cookies at all; a denylist would still send e.g.
            # Django's `messages` cookie (flash message text) verbatim.
            "cookies": {"mode": "off"},
            "url_query_params": {"mode": "denylist", "terms": _SENTRY_PII_TERMS},
            "stack_frame_variables": {"mode": "denylist"},
        },
        environment=SENTRY_ENVIRONMENT or None,
        release=APP_VERSION or None,
    )

# Security (production only)

if not DEBUG:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SECURE_SSL_REDIRECT = True
    SECURE_HSTS_SECONDS = 31_536_000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    SESSION_COOKIE_SECURE = True
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_AGE = 60 * 60 * 24 * 7  # 1 week
    CSRF_COOKIE_SECURE = True
    CSRF_COOKIE_HTTPONLY = True

# Debug toolbar (development only)

if DEBUG:
    try:
        import debug_toolbar  # noqa: F401

        INSTALLED_APPS.append("debug_toolbar")
        MIDDLEWARE.insert(0, "debug_toolbar.middleware.DebugToolbarMiddleware")
        INTERNAL_IPS = ["127.0.0.1"]
    except ImportError:
        pass

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Logging

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
        },
    },
    "root": {
        "handlers": ["console"],
        "level": "WARNING",
    },
    "loggers": {
        "django": {
            "handlers": ["console"],
            "level": "WARNING",
            "propagate": False,
        },
        "django.request": {
            "handlers": ["console"],
            "level": "ERROR",
            "propagate": False,
        },
    },
}

# django-markdownx

MARKDOWNX_MARKDOWN_EXTENSIONS = ["fenced_code"]
# The editor's live preview goes through the same nh3-sanitized renderer as the
# published page. markdownx's default markdownify() returns raw HTML, which the
# widget inserts into the page unsanitized.
MARKDOWNX_MARKDOWNIFY_FUNCTION = "events.templatetags.markdown_filters.render_markdown"
# The markdownx image-upload endpoint is not routed (see config/urls.py):
# rendered Markdown strips <img>, so uploads would only pile up in storage.
