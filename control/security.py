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
import json
import logging
import time
from functools import wraps

from django.conf import settings
from django.core.cache import cache
from django.core.mail import send_mail
from django.http import Http404
from django.shortcuts import redirect
from django.urls import reverse

from core.fields import encrypt_text
from core.throttle import _atomic_hit, client_ip

from .models import AuditLog

logger = logging.getLogger("control")

SESSION_KEY = "control_panel"
PENDING_KEY = "control_pending"
# An AuditLog row with this action and target=<owner email> ends every older panel session of that owner.
# The newest such row id is the owner's session "generation" (durable, append-only, no extra table).
SIGNOUT_ALL_ACTION = "security.signout_all"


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


def audit_server(action: str, target: str = "", *, success: bool = True, **details) -> AuditLog:
    """Audit an action taken on the server (management command), with actor "server"."""
    return AuditLog.objects.create(
        actor_email="server", action=action[:80], target=str(target)[:255], details=details, success=success
    )


def alert_owners(subject: str, body: str) -> None:
    """Best-effort email to every owner (e.g. on each successful panel sign-in)."""
    if not getattr(settings, "CONTROL_LOGIN_ALERTS", True):
        return
    try:
        send_mail(f"[Postzyo Control] {subject}", body, None, sorted(owner_emails()), fail_silently=True)
    except Exception:  # noqa: BLE001
        logger.exception("control alert email failed")


# ---- rate limiting / lockout -------------------------------------------------

def fail_key_ip(ip: str) -> str:
    return f"control_fail_ip:{ip}"


def fail_key_email(email: str) -> str:
    return f"control_fail_email:{str(email).strip().lower()}"


def _fail_keys(request, email: str = "") -> list[str]:
    keys = [fail_key_ip(client_ip(request))]
    if email:
        keys.append(fail_key_email(email))
    return keys


def _limit() -> int:
    return int(getattr(settings, "CONTROL_MAX_FAILURES", 5))


def is_locked(request, email: str = "") -> bool:
    try:
        return any(int(cache.get(k, 0) or 0) >= _limit() for k in _fail_keys(request, email))
    except Exception:  # noqa: BLE001
        # Fail CLOSED here (unlike the public site): the panel is owner-only.
        return True


def note_failure(request, email: str = "") -> None:
    window = int(getattr(settings, "CONTROL_LOCKOUT_SECONDS", 1800))
    for key in _fail_keys(request, email):
        _atomic_hit(key, window)


def consume_attempt(request, email: str = "") -> bool:
    """Count a code attempt BEFORE checking it; False once over the limit (or the cache is down).

    Counting first means a burst of parallel guesses can't all slip in under the limit.
    Call reset_failures() after a correct code.
    """
    window = int(getattr(settings, "CONTROL_LOCKOUT_SECONDS", 1800))
    for key in _fail_keys(request, email):
        hits = _atomic_hit(key, window)
        if hits is None or hits > _limit():
            return False
    return True


def reset_failures(request, email: str = "") -> None:
    try:
        cache.delete_many(_fail_keys(request, email))
    except Exception:  # noqa: BLE001
        pass


def list_lockouts(extra_ips=()) -> list[dict]:
    """Current failure counters for the owner emails and for IPs seen failing in the lockout window.

    shortcut: cache keys can't be listed portably, so IPs come from recent failed audit rows (+ extra_ips).
    """
    from datetime import timedelta

    from django.utils import timezone

    window = int(getattr(settings, "CONTROL_LOCKOUT_SECONDS", 1800))
    since = timezone.now() - timedelta(seconds=window)
    ips = set(AuditLog.objects.filter(success=False, at__gte=since).exclude(ip="").values_list("ip", flat=True))
    ips.update(ip for ip in extra_ips if ip)
    rows = [("email", e, fail_key_email(e)) for e in sorted(owner_emails())]
    rows += [("ip", ip, fail_key_ip(ip)) for ip in sorted(ips)]
    out = []
    for kind, value, key in rows:
        try:
            count = int(cache.get(key, 0) or 0)
        except Exception:  # noqa: BLE001
            count = 0
        if count:
            out.append({"kind": kind, "value": value, "count": count, "locked": count >= _limit()})
    return out


def clear_lockout(kind: str, value: str) -> bool:
    key = {"email": fail_key_email, "ip": fail_key_ip}.get(kind)
    if not key or not value:
        return False
    cache.delete(key(value))
    return True


# ---- panel session -----------------------------------------------------------

def session_generation(email: str) -> int:
    return (
        AuditLog.objects.filter(action=SIGNOUT_ALL_ACTION, target=str(email).lower())
        .order_by("-id").values_list("id", flat=True).first()
        or 0
    )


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
        "gen": session_generation(email),
    }


def end_session(request) -> None:
    request.session.pop(SESSION_KEY, None)
    request.session.pop(PENDING_KEY, None)
    request.session.pop("control_reenroll", None)
    request.session.pop("control_stepup_next", None)
    request.session.pop("control_stepup_replay", None)


def signout_everywhere(request, email: str, *, keep_current: bool = True) -> None:
    """End every panel session of this owner (all browsers); optionally keep the caller's."""
    row = AuditLog.objects.create(
        actor_email=email, action=SIGNOUT_ALL_ACTION, target=email.lower(),
        ip=client_ip(request)[:64], user_agent=str(request.META.get("HTTP_USER_AGENT", ""))[:255],
    )
    data = request.session.get(SESSION_KEY)
    if keep_current and isinstance(data, dict):
        data["gen"] = row.id
        request.session[SESSION_KEY] = data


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
    if int(data.get("gen", 0) or 0) != session_generation(data["email"]):
        return None  # "sign out everywhere" (or a server-side authenticator reset) ended this session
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
    response["X-Content-Type-Options"] = "nosniff"
    response["Cross-Origin-Opener-Policy"] = "same-origin"
    response["Cross-Origin-Resource-Policy"] = "same-origin"
    response["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(), payment=(), usb=()"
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
        user = getattr(request, "user", None)
        if data and user is not None and user.is_authenticated and not is_owner_email(user.email):
            # Someone else signed into the app in this browser: the owner's panel session ends.
            data = None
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
            # Keep what the owner typed so the change can be submitted again after the code
            # (encrypted: it may hold an API key). Uploaded files are not kept.
            # Never for settings (API keys must not be echoed into a page) or sign-in codes.
            sensitive = "/settings/" in request.path or "/security/" in request.path
            fields = [
                (k, v)
                for k, values in request.POST.lists()
                if k not in {"csrfmiddlewaretoken", "code", "current_code"}
                for v in values
            ]
            if sensitive:
                request.session.pop("control_stepup_replay", None)
                return redirect(reverse("control:stepup"))
            request.session["control_stepup_replay"] = encrypt_text(json.dumps(fields))
            return redirect(reverse("control:stepup"))
        return view(request, *args, **kwargs)

    return control_required(wrapper)
