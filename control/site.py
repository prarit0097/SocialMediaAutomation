"""Public-site controls (OWNED BY: pages agent): page on/off, maintenance mode, announcement banner, signups switch.

The whole config is one JSON blob in ContentOverride(key="site:config"), cached write-through.
Every read fails OPEN (defaults = site fully on) so a cache/DB outage never takes the site down.
"""

import logging

from django.core.cache import cache
from django.http import Http404
from django.shortcuts import render
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from . import security

logger = logging.getLogger("control")

CONFIG_KEY = "site:config"
CACHE_KEY = "control:site:config"
CACHE_SECONDS = 60  # safety net for per-process caches; saves write the cache directly

# url name (namespace:name) -> (label, kind). The Google callback and the panel are deliberately absent:
# they can never be switched off (panel sign-in depends on the callback).
PAGES = {
    "landing": ("Home page", "public"),
    "pricing": ("Pricing", "public"),
    "help": ("Help", "public"),
    "blog_index": ("Blog index", "public"),
    "blog_article": ("Blog articles", "public"),
    "privacy_policy": ("Privacy policy", "public"),
    "terms": ("Terms", "public"),
    "data_deletion": ("Data deletion", "public"),
    "signup": ("Signup page", "public"),
    "login": ("Login page", "public"),
    "google_signup_start": ("Google sign-in / sign-up start", "public"),
    "homepage_assistant": ("Homepage assistant", "public"),
    "dashboard:home": ("Dashboard home", "app"),
    "dashboard:accounts": ("Accounts", "app"),
    "dashboard:overview": ("Overview", "app"),
    "dashboard:scheduler": ("Scheduler", "app"),
    "dashboard:planning": ("Planning", "app"),
    "dashboard:insights": ("Insights", "app"),
    "dashboard:ai_insights": ("AI Insights", "app"),
    "dashboard:profile": ("Profile", "app"),
    "dashboard:subscription": ("Subscription", "app"),
}
# Several URL names that one toggle covers.
PAGE_ALIASES = {
    "homepage_assistant_ask": "homepage_assistant",
    "homepage_assistant_follow_up": "homepage_assistant",
}
# Always reachable, even in maintenance: payments, OAuth callback, media, health, and app sign-in so owners get in.
MAINTENANCE_EXEMPT = {
    "google_signup_callback",
    "dashboard:razorpay_webhook",
    "serve_media",
    "login",
    "logout",
    "google_signup_start",
}
EXEMPT_PATH_PREFIXES = ("/static/", "/media/", "/health")

BANNER_STYLES = ("info", "warn", "success")
BANNER_AUDIENCES = ("public", "app", "both")


def default_config() -> dict:
    return {
        "maintenance": {"on": False, "message": "", "until": ""},
        "disabled": [],
        "signups_open": True,
        "banner": {"on": False, "text": "", "style": "info", "audience": "both", "link": "", "link_text": "",
                   "starts": "", "ends": ""},
    }


def _merge(data) -> dict:
    cfg = default_config()
    if not isinstance(data, dict):
        return cfg
    for key in ("maintenance", "banner"):
        if isinstance(data.get(key), dict):
            cfg[key].update(data[key])
    if isinstance(data.get("disabled"), list):
        cfg["disabled"] = [n for n in data["disabled"] if n in PAGES]
    if "signups_open" in data:
        cfg["signups_open"] = bool(data["signups_open"])
    return cfg


def get_config() -> dict:
    try:
        data = cache.get(CACHE_KEY)
        if data is None:
            from .models import ContentOverride

            row = ContentOverride.objects.filter(key=CONFIG_KEY).first()
            data = row.data if row else {}
            cache.set(CACHE_KEY, data, CACHE_SECONDS)
        return _merge(data)
    except Exception:  # noqa: BLE001 - fail open
        logger.exception("site config read failed; using defaults")
        return default_config()


def save_config(cfg: dict, updated_by: str = "") -> None:
    from .models import ContentOverride

    ContentOverride.objects.update_or_create(key=CONFIG_KEY, defaults={"data": cfg, "updated_by": updated_by})
    try:
        cache.set(CACHE_KEY, cfg, CACHE_SECONDS)
    except Exception:  # noqa: BLE001
        logger.exception("site config cache write failed")


def signups_open() -> bool:
    return get_config()["signups_open"]


def signup_allowed(email: str) -> bool:
    """New-account creation: open signups, or (when closed) owners and emails with an active free grant."""
    if signups_open() or security.is_owner_email(email):
        return True
    try:
        from types import SimpleNamespace

        from .access import full_access_end

        return full_access_end(SimpleNamespace(is_authenticated=True, email=email)) is not None
    except Exception:  # noqa: BLE001 - closed means closed if the grant lookup fails
        logger.exception("grant lookup failed during closed signups")
        return False


def parse_when(value):
    """ISO / datetime-local string -> aware datetime (site time zone), or None."""
    if not value:
        return None
    try:
        dt = parse_datetime(str(value))
    except ValueError:
        return None
    if dt and timezone.is_naive(dt):
        dt = timezone.make_aware(dt)
    return dt


def _view_name(match) -> str:
    name = match.view_name if match else ""
    return PAGE_ALIASES.get(name, name)


def _is_owner(request) -> bool:
    if security.current_owner_email(request):
        return True
    user = getattr(request, "user", None)
    return bool(user and user.is_authenticated and security.is_owner_email(user.email))


def _unavailable(request, cfg, *, maintenance: bool):
    until = parse_when(cfg["maintenance"].get("until")) if maintenance else None
    response = render(
        request,
        "control/maintenance.html",
        {"maintenance": maintenance, "message": cfg["maintenance"].get("message", "") if maintenance else "",
         "until": until if until and until > timezone.now() else None},
        status=503,
    )
    response["Retry-After"] = "600"
    response["Cache-Control"] = "no-store"
    return response


class SiteControlMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        match = getattr(request, "resolver_match", None)
        if not match or "control" in match.namespaces or request.path.startswith(EXEMPT_PATH_PREFIXES):
            return None
        cfg = get_config()
        name = _view_name(match)
        try:
            if cfg["maintenance"].get("on") and name not in MAINTENANCE_EXEMPT and not _is_owner(request):
                return _unavailable(request, cfg, maintenance=True)
        except Exception:  # noqa: BLE001 - fail open
            logger.exception("maintenance check failed")
        if name in cfg["disabled"]:
            if PAGES[name][1] == "public":
                raise Http404()
            return _unavailable(request, cfg, maintenance=False)
        return None


def active_banner(request, cfg=None):
    cfg = cfg or get_config()
    b = cfg["banner"]
    if not b.get("on") or not str(b.get("text", "")).strip():
        return None
    now = timezone.now()
    starts, ends = parse_when(b.get("starts")), parse_when(b.get("ends"))
    if (starts and now < starts) or (ends and now >= ends):
        return None
    area = "app" if request.path.startswith("/dashboard/") else "public"
    if b.get("audience") not in ("both", area):
        return None
    return b


def site_context(request):
    try:
        return {"site_banner": active_banner(request)}
    except Exception:  # noqa: BLE001 - fail open
        logger.exception("site banner context failed")
        return {}
