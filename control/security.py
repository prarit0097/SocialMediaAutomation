"""Core security layer of the owner control panel.

Layers, outermost first:
 1. Obscure URL prefix (settings.CONTROL_PANEL_PATH); everything else 404s.
 2. Optional IP allowlist (CONTROL_IP_ALLOWLIST).
 3. Google sign-in with a verified email, fresh re-authentication (max_age) and a nonce.
 4. Server-side email allowlist (settings.CONTROL_OWNER_EMAILS), re-checked on EVERY request.
 5. Authenticator-app code (TOTP) with replay protection, or a one-time backup code.
 6. Rate limits + lockout on every sign-in step.
 7. Short panel session: idle + absolute timeout, bound to the browser (user agent).
 8. Step-up: sensitive changes need a fresh code within CONTROL_STEPUP_SECONDS.
 9. Audit log of every attempt and change, and an email alert on each sign-in.
10. no-store / noindex / frame-deny headers on every panel response.
"""

import hashlib
import logging
import time
from functools import wraps

from django.conf import settings
from django.core.cache import cache
from django.core.mail import send_mail
from django.http import Http404
from django.shortcuts import redirect
from django.urls import reverse

from core.throttle import client_ip

from .models import AuditLog

logger = logging.getLogger("control")

SESSION_KEY = "control_panel"
PENDING_KEY = "control_pending"


def owner_emails() -> set[str]:
    return {str(e).strip().lower() for e in getattr(settings, "CONTROL_OWNER_EMAILS", []) if str(e).strip()}


def is_owner_email(email) -> bool:
    return bool(email) and str(email).strip().lower() in owner_emails()


def _ua_hash(request) -> str:
    return hashlib.sha256(str(request.META.get("HTTP_USER_AGENT", "")).encode()).hexdigest()


def ip_allowed(request) -> bool:
    allow = [ip.strip() for ip in getattr(settings, "CONTROL_IP_ALLOWLIST", []) if str(ip).strip()]
    return not allow or client_ip(request) in allow


def audit(request, action: str, target: str = "", *, success: bool = True, email: str = "", **details) -> None:
    """Record one audit entry. Never pass secret values in details."""
    if not email:
        email = current_owner_email(request) or (request.session.get(PENDING_KEY) or {}).get("email", "")
    try:
        AuditLog.objects.create(
            actor_email=email or "",
            action=action[:80],
            target=str(target)[:255],
            details=details,
            ip=client_ip(request)[:64],
            user_agent=str(request.META.get("HTTP_USER_AGENT", ""))[:255],
            success=success,
        )
    except Exception:  # noqa: BLE001 - auditing must never break the request
        logger.exception("control audit write failed for %s", action)


def alert_owners(subject: str, body: str) -> None:
    """Best-effort email to every owner (e.g. on each successful panel sign-in)."""
    if not getattr(settings, "CONTROL_LOGIN_ALERTS", True):
        return
    try:
        send_mail(f"[Postzyo Control] {subject}", body, None, sorted(owner_emails()), fail_silently=True)
    except Exception:  # noqa: BLE001
        logger.exception("control alert email failed")


# ---- rate limiting / lockout -------------------------------------------------

def _fail_keys(request, email: str = "") -> list[str]:
    keys = [f"control_fail_ip:{client_ip(request)}"]
    if email:
        keys.append(f"control_fail_email:{email.lower()}")
    return keys


def is_locked(request, email: str = "") -> bool:
    limit = int(getattr(settings, "CONTROL_MAX_FAILURES", 5))
    try:
        return any(int(cache.get(k, 0) or 0) >= limit for k in _fail_keys(request, email))
    except Exception:  # noqa: BLE001
        # Fail CLOSED here (unlike the public site): the panel is owner-only.
        return True


def note_failure(request, email: str = "") -> None:
    window = int(getattr(settings, "CONTROL_LOCKOUT_SECONDS", 1800))
    for key in _fail_keys(request, email):
        try:
            cache.add(key, 0, timeout=window)
            cache.incr(key)
        except Exception:  # noqa: BLE001
            pass


def reset_failures(request, email: str = "") -> None:
    try:
        cache.delete_many(_fail_keys(request, email))
    except Exception:  # noqa: BLE001
        pass


# ---- panel session -----------------------------------------------------------

def start_session(request, email: str) -> None:
    request.session.cycle_key()  # new session id on privilege change (anti-fixation)
    now = int(time.time())
    request.session.pop(PENDING_KEY, None)
    request.session[SESSION_KEY] = {
        "email": email.lower(),
        "started": now,
        "last_seen": now,
        "stepup_at": now,
        "ua": _ua_hash(request),
        "ip": client_ip(request),
    }


def end_session(request) -> None:
    request.session.pop(SESSION_KEY, None)
    request.session.pop(PENDING_KEY, None)


def _valid_panel(request):
    data = request.session.get(SESSION_KEY)
    if not isinstance(data, dict):
        return None
    now = int(time.time())
    if not is_owner_email(data.get("email")):
        return None
    if data.get("ua") != _ua_hash(request):
        return None
    if getattr(settings, "CONTROL_BIND_IP", False) and data.get("ip") != client_ip(request):
        return None
    if now - int(data.get("last_seen", 0)) > int(getattr(settings, "CONTROL_IDLE_SECONDS", 900)):
        return None
    if now - int(data.get("started", 0)) > int(getattr(settings, "CONTROL_MAX_SESSION_SECONDS", 28800)):
        return None
    return data


def current_owner_email(request) -> str:
    data = _valid_panel(request)
    return data["email"] if data else ""


def mark_stepup(request) -> None:
    data = request.session.get(SESSION_KEY)
    if isinstance(data, dict):
        data["stepup_at"] = int(time.time())
        request.session[SESSION_KEY] = data


def has_fresh_stepup(request) -> bool:
    data = _valid_panel(request)
    if not data:
        return False
    return int(time.time()) - int(data.get("stepup_at", 0)) <= int(getattr(settings, "CONTROL_STEPUP_SECONDS", 300))


def _panel_headers(response):
    response["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
    response["Pragma"] = "no-cache"
    response["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    response["X-Frame-Options"] = "DENY"
    response["Referrer-Policy"] = "no-referrer"
    response["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' data: https:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; font-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
        "form-action 'self' https://accounts.google.com; base-uri 'none'; object-src 'none'"
    )
    return response


def panel_public(view):
    """For the sign-in pages: IP allowlist + security headers, no session needed."""

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not ip_allowed(request):
            raise Http404()
        return _panel_headers(view(request, *args, **kwargs))

    return wrapper


def control_required(view):
    """Every panel page: valid owner session (re-checked each request) or back to sign-in."""

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not ip_allowed(request):
            raise Http404()
        data = _valid_panel(request)
        if not data:
            if request.session.get(SESSION_KEY):
                audit(request, "session.expired", success=False, email=str(request.session[SESSION_KEY].get("email", "")))
            end_session(request)
            return _panel_headers(redirect(reverse("control:login")))
        data["last_seen"] = int(time.time())
        request.session[SESSION_KEY] = data
        request.control_email = data["email"]
        return _panel_headers(view(request, *args, **kwargs))

    return wrapper


def stepup_required(view):
    """Sensitive changes: a POST needs an Authenticator code entered within the step-up window."""

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if request.method == "POST" and not has_fresh_stepup(request):
            request.session["control_stepup_next"] = request.get_full_path()
            return redirect(reverse("control:stepup"))
        return view(request, *args, **kwargs)

    return control_required(wrapper)
