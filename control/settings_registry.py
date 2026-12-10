"""Every app setting the owner can change from the control panel.

`live=True`: the app reads it at call time, so a panel change applies on the next request / task.
`live=False`: read once when a process starts (Django's SecurityMiddleware); applies after a restart.
Settings that are baked into other structures at import (CACHES, DATABASES, Celery config, the beat
schedule, cookie/SSL security switches) cannot be honoured from the database; they stay in `.env` and
are listed read-only in ENV_ONLY, next to the BOOTSTRAP values (secret key, encryption keys, ...).
"""

import re
from dataclasses import dataclass

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator, validate_email


@dataclass(frozen=True)
class Setting:
    key: str
    group: str
    type: str  # str | email | url | int | bool | list | int_list | choice | rate
    label: str
    help: str = ""
    secret: bool = False
    live: bool = True
    choices: tuple = ()
    default: object = None  # only for keys that settings.py does not define (plan pricing)
    min: int = 0
    max: int | None = None
    blank: bool = True


S = Setting
REGISTRY = (
    # ---- AI
    S("AI_PROVIDER", "AI", "choice", "AI provider", "Which API answers AI requests.", choices=("openai", "openrouter")),
    S("OPENAI_API_KEY", "AI", "str", "OpenAI API key", secret=True),
    S("OPENAI_MODEL", "AI", "str", "OpenAI model", "Model id, e.g. gpt-4o-mini.", blank=False),
    S("OPENAI_BASE_URL", "AI", "url", "OpenAI base URL", blank=False),
    S("OPENAI_TIMEOUT_SECONDS", "AI", "int", "AI request timeout (seconds)", min=1, max=600),
    S("OPENAI_MAX_TOKENS", "AI", "int", "Max tokens per AI reply", min=1, max=200000),
    S("OPENROUTER_API_KEY", "AI", "str", "OpenRouter API key", secret=True),
    S("OPENROUTER_MODEL", "AI", "str", "OpenRouter model", blank=False),
    S("OPENROUTER_BASE_URL", "AI", "url", "OpenRouter base URL", blank=False),
    S("AI_DAILY_LIMIT_PER_USER", "AI", "int", "AI requests per user per day", min=0, max=100000),
    # ---- Payments
    S("RAZORPAY_KEY_ID", "Payments", "str", "Razorpay key id", "Public key id (rzp_live_... / rzp_test_...)."),
    S("RAZORPAY_KEY_SECRET", "Payments", "str", "Razorpay key secret", secret=True),
    S("RAZORPAY_WEBHOOK_SECRET", "Payments", "str", "Razorpay webhook secret", "Empty disables the webhook.", secret=True),
    S("RAZORPAY_CURRENCY", "Payments", "choice", "Currency", choices=("INR",)),
    S("RAZORPAY_VERIFY_CAPTURE", "Payments", "bool", "Verify payment capture with Razorpay"),
    S("SUBSCRIPTION_HOLD_SECONDS", "Payments", "int", "Pending-order hold (seconds)", min=60, max=604800),
    S("ENFORCE_SUBSCRIPTION_IN_TASKS", "Payments", "bool", "Enforce subscription in background tasks"),
    # ---- Plans & pricing (not in settings.py; defaults live here)
    S("PLAN_MONTHLY_TITLE", "Plans & pricing", "str", "Monthly plan title", default="Monthly Growth Plan", blank=False),
    S("PLAN_MONTHLY_PRICE_PAISE", "Plans & pricing", "int", "Monthly price (paise)",
      "Amount charged, in paise (600000 = INR 6,000). Update the label too.", default=600000, min=100, max=100000000),
    S("PLAN_MONTHLY_PRICE_LABEL", "Plans & pricing", "str", "Monthly price label", default="INR 6,000 / month", blank=False),
    S("PLAN_MONTHLY_TAGLINE", "Plans & pricing", "str", "Monthly plan tagline",
      default="Perfect for fast monthly execution and iteration."),
    S("PLAN_YEARLY_TITLE", "Plans & pricing", "str", "Yearly plan title", default="Yearly Scale Plan", blank=False),
    S("PLAN_YEARLY_PRICE_PAISE", "Plans & pricing", "int", "Yearly price (paise)",
      "Amount charged, in paise (7000000 = INR 70,000). Update the label too.", default=7000000, min=100, max=1000000000),
    S("PLAN_YEARLY_PRICE_LABEL", "Plans & pricing", "str", "Yearly price label", default="INR 70,000 / year", blank=False),
    S("PLAN_YEARLY_TAGLINE", "Plans & pricing", "str", "Yearly plan tagline",
      default="Best value for long-term growth operations."),
    # ---- Meta
    S("META_APP_ID", "Meta", "str", "Meta app id"),
    S("META_APP_SECRET", "Meta", "str", "Meta app secret", secret=True),
    S("META_REDIRECT_URI", "Meta", "url", "Meta OAuth redirect URI", blank=False),
    S("META_GRAPH_VERSION", "Meta", "str", "Graph API version", "e.g. v22.0", blank=False),
    S("META_REQUEST_RETRY_ATTEMPTS", "Meta", "int", "Request retry attempts", max=10),
    S("META_POST_STATS_TIMEOUT", "Meta", "int", "Post stats timeout (seconds)", min=1, max=300),
    S("META_POST_STATS_RETRIES", "Meta", "int", "Post stats retries", max=10),
    S("META_IG_READY_TIMEOUT", "Meta", "int", "Instagram media ready timeout (seconds)", min=1, max=3600),
    S("META_IG_READY_POLL_INTERVAL", "Meta", "int", "Instagram ready poll interval (seconds)", min=1, max=600),
    S("META_PAGES_CATALOG_CACHE_TTL", "Meta", "int", "Pages catalog cache (seconds)", max=86400),
    S("META_USAGE_CACHE_TTL", "Meta", "int", "App usage cache (seconds)", max=86400),
    S("META_APP_USAGE_STOP_PCT", "Meta", "int", "Stop calls at app usage %", max=100),
    S("META_INSIGHTS_USAGE_THROTTLE", "Meta", "bool", "Throttle insights on high app usage"),
    S("META_RATE_LIMIT_RETRY_COUNTDOWN", "Meta", "int", "Rate-limit retry delay (seconds)", max=86400),
    # ---- Google login
    S("GOOGLE_OAUTH_CLIENT_ID", "Google login", "str", "Google OAuth client id"),
    S("GOOGLE_OAUTH_CLIENT_SECRET", "Google login", "str", "Google OAuth client secret", secret=True),
    S("GOOGLE_OAUTH_REDIRECT_URI", "Google login", "url", "Google OAuth redirect URI",
      "Changing this can lock you out of the panel; test in a second browser first."),
    # ---- Email
    S("EMAIL_BACKEND", "Email", "choice", "Email backend", choices=(
        "django.core.mail.backends.smtp.EmailBackend",
        "django.core.mail.backends.console.EmailBackend",
        "django.core.mail.backends.dummy.EmailBackend",
    )),
    S("EMAIL_HOST", "Email", "str", "SMTP host"),
    S("EMAIL_PORT", "Email", "int", "SMTP port", min=1, max=65535),
    S("EMAIL_HOST_USER", "Email", "str", "SMTP user"),
    S("EMAIL_HOST_PASSWORD", "Email", "str", "SMTP password", secret=True),
    S("EMAIL_USE_TLS", "Email", "bool", "Use STARTTLS"),
    S("EMAIL_USE_SSL", "Email", "bool", "Use SSL"),
    S("DEFAULT_FROM_EMAIL", "Email", "str", "From address", 'e.g. Postzyo Support <no-reply@example.com>', blank=False),
    S("HELP_SUPPORT_EMAIL", "Email", "email", "Help form recipient", blank=False),
    # ---- Publishing
    S("PUBLISH_CLAIMS_ENABLED", "Publishing", "bool", "Atomic publish claims"),
    S("PUBLISH_CANARY_USER_IDS", "Publishing", "int_list", "Canary user ids", "Comma-separated; empty = everyone."),
    S("MAX_UPLOAD_FILE_BYTES", "Publishing", "int", "Max upload size (bytes)", min=1024),
    # ---- Insights
    S("DAILY_INSIGHTS_POST_LIMIT", "Insights", "int", "Daily refresh: posts per account", max=10000),
    S("DAILY_INSIGHTS_POST_STATS_LIMIT", "Insights", "int", "Daily refresh: post stats per account", max=10000),
    S("INSIGHTS_RESPONSE_CACHE_TTL", "Insights", "int", "Insights response cache (seconds)", max=86400),
    S("ACCOUNTS_LIST_CACHE_TTL", "Insights", "int", "Accounts list cache (seconds)", max=86400),
    S("BULK_REFRESH_STALE_MINUTES", "Insights", "int", "Bulk refresh stale after (minutes)", max=10080),
    S("FORCE_REFRESH_IG_GUARD_MINUTES", "Insights", "int", "Instagram force-refresh guard (minutes)", max=10080),
    S("FORCE_REFRESH_IG_GUARD_DUE_LIMIT", "Insights", "int", "Instagram force-refresh due limit", max=1000),
    S("FORCE_REFRESH_APP_USAGE_BLOCK_PCT", "Insights", "int", "Block force refresh at app usage %", max=100),
    S("FORCE_REFRESH_ALL_COOLDOWN_SECONDS", "Insights", "int", "Refresh-all cooldown (seconds)", max=86400),
    S("FORCE_REFRESH_INLINE_FALLBACK_MAX", "Insights", "int", "Inline refresh fallback max", max=1000),
    S("INSIGHT_SNAPSHOT_RETENTION_PER_ACCOUNT", "Insights", "int", "Snapshots kept per account", min=1, max=10000),
    # ---- Limits
    S("LOGIN_FAILURE_LIMIT", "Limits", "int", "Login failures per IP", min=1, max=10000),
    S("LOGIN_USER_FAILURE_LIMIT", "Limits", "int", "Login failures per user", min=1, max=10000),
    S("LOGIN_FAILURE_WINDOW_SECONDS", "Limits", "int", "Login failure window (seconds)", min=1, max=604800),
    S("HELP_FORM_RATE", "Limits", "rate", "Help form rate", "Like 5/h (s, m, h or d)."),
    # ---- Site
    S("PUBLIC_BASE_URL", "Site", "url", "Public base URL"),
    S("SEO_CANONICAL_ORIGIN", "Site", "url", "SEO canonical origin", blank=False),
    S("TRUSTED_PROXY_HOPS", "Site", "int", "Trusted proxy hops", "Reverse proxies in front of the app.", max=10),
    # ---- Security (session lifetime is read per request; the HTTP headers need a restart)
    S("SESSION_COOKIE_AGE", "Security", "int", "User session lifetime (seconds)", min=300, max=31536000),
    S("SESSION_EXPIRE_AT_BROWSER_CLOSE", "Security", "bool", "Expire session at browser close"),
    S("SECURE_REFERRER_POLICY", "Security", "choice", "Referrer-Policy header", live=False, choices=(
        "same-origin", "strict-origin-when-cross-origin", "strict-origin", "no-referrer", "origin")),
    S("SECURE_CROSS_ORIGIN_OPENER_POLICY", "Security", "choice", "Cross-Origin-Opener-Policy", live=False,
      choices=("same-origin", "same-origin-allow-popups", "unsafe-none")),
    S("SECURE_HSTS_SECONDS", "Security", "int", "HSTS max-age (seconds)", live=False, max=63072000),
)

BY_KEY = {s.key: s for s in REGISTRY}

GROUPS = tuple(dict.fromkeys(s.group for s in REGISTRY))

# Never editable from the panel; shown read-only as set / not set.
BOOTSTRAP = (
    "SECRET_KEY", "FERNET_KEY", "FERNET_KEYS", "DATABASE_URL", "REDIS_URL", "ALLOWED_HOSTS",
    "CSRF_TRUSTED_ORIGINS", "DEBUG", "DJANGO_ADMIN_ENABLED", "CONTROL_OWNER_EMAILS", "CONTROL_PANEL_PATH",
    "CONTROL_IP_ALLOWLIST", "CONTROL_BIND_IP", "CONTROL_IDLE_SECONDS", "CONTROL_MAX_SESSION_SECONDS",
    "CONTROL_STEPUP_SECONDS", "CONTROL_GOOGLE_MAX_AGE", "CONTROL_MAX_FAILURES", "CONTROL_LOCKOUT_SECONDS",
    "CONTROL_LOGIN_ALERTS",
)
# Baked into other settings when Django starts; change them in .env and redeploy.
ENV_ONLY = (
    "TIME_ZONE", "CACHE_BACKEND", "CACHE_DEFAULT_TIMEOUT_SECONDS", "DB_CONN_MAX_AGE", "DB_CONN_HEALTH_CHECKS",
    "CELERY_TIMEZONE", "CELERY_PUBLISH_RATE_LIMIT", "CELERY_INSIGHTS_REFRESH_RATE_LIMIT",
    "CELERY_WORKER_MAX_TASKS_PER_CHILD", "CELERY_TASK_SOFT_TIME_LIMIT", "CELERY_TASK_TIME_LIMIT",
    "DAILY_INSIGHTS_ENABLED", "DAILY_INSIGHTS_SCHEDULE_HOUR", "DAILY_INSIGHTS_SCHEDULE_MINUTE",
    "INSIGHT_SNAPSHOT_PRUNE_ENABLED", "INSIGHT_SNAPSHOT_PRUNE_HOUR", "INSIGHT_SNAPSHOT_PRUNE_MINUTE",
    "SECURE_SSL_REDIRECT", "SESSION_COOKIE_SECURE", "CSRF_COOKIE_SECURE", "SESSION_COOKIE_HTTPONLY",
    "SESSION_COOKIE_SAMESITE", "CSRF_COOKIE_SAMESITE", "SESSION_SAVE_EVERY_REQUEST",
    "SECURE_HSTS_INCLUDE_SUBDOMAINS", "SECURE_HSTS_PRELOAD", "SECURE_CROSS_ORIGIN_RESOURCE_POLICY",
    "TRUST_REVERSE_PROXY",
)

_RATE = re.compile(r"^\d{1,6}/[smhd]$")
_TRUE = {"true", "1", "yes", "on"}
_FALSE = {"false", "0", "no", "off"}


def parse(entry: Setting, raw) -> object:
    """Turn the stored / submitted text into the typed value. Raises ValidationError."""
    text = str(raw if raw is not None else "").strip()
    if "\n" in text or "\r" in text or len(text) > 2000:
        raise ValidationError("Use a single line of at most 2000 characters.")
    if entry.type == "bool":
        if text.lower() in _TRUE:
            return True
        if text.lower() in _FALSE:
            return False
        raise ValidationError("Choose true or false.")
    if entry.type == "int":
        try:
            value = int(text)
        except ValueError:
            raise ValidationError("Enter a whole number.") from None
        if value < entry.min or (entry.max is not None and value > entry.max):
            raise ValidationError(f"Enter a number from {entry.min} to {entry.max if entry.max is not None else 'any'}.")
        return value
    if entry.type in ("list", "int_list"):
        items = [item.strip() for item in text.split(",") if item.strip()]
        if entry.type == "int_list":
            if not all(item.isdigit() for item in items):
                raise ValidationError("Enter whole numbers separated by commas.")
            return [int(item) for item in items]
        return items
    if not text:
        if entry.blank and entry.type != "choice":
            return ""
        raise ValidationError("This setting cannot be empty.")
    if entry.type == "choice" and text not in entry.choices:
        raise ValidationError("Pick one of the listed options.")
    if entry.type == "email":
        validate_email(text)
    if entry.type == "url":
        URLValidator(schemes=["http", "https"])(text)
    if entry.type == "rate" and not _RATE.match(text):
        raise ValidationError("Use the form <number>/<s|m|h|d>, e.g. 5/h.")
    return text


def serialize(entry: Setting, value) -> str:
    """Typed value -> the text stored in RuntimeSetting.value."""
    if entry.type == "bool":
        return "true" if value else "false"
    if entry.type in ("list", "int_list"):
        return ",".join(str(v) for v in value)
    return str(value)
