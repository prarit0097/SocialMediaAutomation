"""Owner sign-in: Google (fresh, verified, allowlisted) -> Authenticator code -> short panel session."""

import base64
import hashlib
import hmac
import json
import secrets
import time
from urllib.parse import urlencode

import requests
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from core.throttle import is_ip_rate_limited

from . import security, totp
from .models import OwnerBackupCode, OwnerTOTP

PENDING_TTL_SECONDS = 300
GOOGLE_ISSUERS = {"accounts.google.com", "https://accounts.google.com"}


def _google_cfg():
    from .runtime import get_setting

    return {
        "client_id": str(get_setting("GOOGLE_OAUTH_CLIENT_ID") or "").strip(),
        "client_secret": str(get_setting("GOOGLE_OAUTH_CLIENT_SECRET") or "").strip(),
        "redirect_uri": str(get_setting("GOOGLE_OAUTH_REDIRECT_URI") or "").strip(),
    }


def _denied(request, reason: str, email: str = ""):
    security.note_failure(request, email)
    security.audit(request, "login.denied", success=False, email=email, reason=reason)
    security.end_session(request)
    return render(request, "control/denied.html", status=403)


def _pending(request):
    data = request.session.get(security.PENDING_KEY)
    if not isinstance(data, dict) or not security.is_owner_email(data.get("email")):
        return None
    if time.time() - float(data.get("at", 0)) > PENDING_TTL_SECONDS:
        return None
    return data


@security.panel_public
def login_view(request):
    if security.current_owner_email(request):
        return redirect("control:home")
    return render(request, "control/login.html", {"locked": security.is_locked(request)})


@require_POST
@security.panel_public
def google_start(request):
    if security.is_locked(request) or is_ip_rate_limited(request, "control_google_start", "10/m"):
        return redirect("control:login")
    cfg = _google_cfg()
    if not (cfg["client_id"] and cfg["client_secret"] and cfg["redirect_uri"]):
        return render(request, "control/denied.html", {"message": "Google sign-in is not configured."}, status=503)
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    if not request.session.session_key:
        request.session.save()
    request.session["google_oauth_state"] = state
    # The shared Google callback (accounts.views) sees purpose=control and hands off to google_callback below.
    cache.set(f"google_oauth_state:{state}", {"purpose": "control", "nonce": nonce}, timeout=600)
    query = urlencode(
        {
            "client_id": cfg["client_id"],
            "redirect_uri": cfg["redirect_uri"],
            "response_type": "code",
            "scope": "openid email profile",
            "state": state,
            "nonce": nonce,
            "prompt": "select_account",
            # Force a recent Google re-authentication; checked against auth_time below.
            "max_age": str(int(getattr(settings, "CONTROL_GOOGLE_MAX_AGE", 300))),
        }
    )
    return redirect(f"https://accounts.google.com/o/oauth2/v2/auth?{query}")


def is_control_state(state: str) -> bool:
    data = cache.get(f"google_oauth_state:{state}") if state else None
    return isinstance(data, dict) and data.get("purpose") == "control"


def _id_token_claims(id_token: str) -> dict:
    # Received directly from Google's token endpoint over TLS with our client secret,
    # so (per OIDC core 3.1.3.7) the signature check may be skipped; claims are still validated.
    try:
        payload = id_token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except Exception:  # noqa: BLE001
        return {}


@security.panel_public
def google_callback(request):
    """Called by accounts.views.google_signup_callback when the state belongs to the panel."""
    code = (request.GET.get("code") or "").strip()
    state = (request.GET.get("state") or "").strip()
    cached = cache.get(f"google_oauth_state:{state}") if state else None
    cache.delete(f"google_oauth_state:{state}")
    session_state = str(request.session.pop("google_oauth_state", "") or "")
    if not code or not cached or not hmac.compare_digest(session_state, state):
        return _denied(request, "bad_state")
    if security.is_locked(request):
        return _denied(request, "locked")

    cfg = _google_cfg()
    try:
        resp = requests.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code": code,
                "client_id": cfg["client_id"],
                "client_secret": cfg["client_secret"],
                "redirect_uri": cfg["redirect_uri"],
                "grant_type": "authorization_code",
            },
            timeout=20,
        )
        payload = resp.json() if resp.status_code < 400 and resp.content else {}
    except (requests.RequestException, ValueError):
        payload = {}
    claims = _id_token_claims(str(payload.get("id_token") or ""))
    email = str(claims.get("email") or "").strip().lower()
    now = time.time()
    max_age = int(getattr(settings, "CONTROL_GOOGLE_MAX_AGE", 300))

    if (
        claims.get("iss") not in GOOGLE_ISSUERS
        or claims.get("aud") != cfg["client_id"]
        or float(claims.get("exp") or 0) < now
        or not hmac.compare_digest(str(claims.get("nonce") or ""), str(cached.get("nonce") or ""))
    ):
        return _denied(request, "bad_token", email)
    if claims.get("email_verified") is not True and str(claims.get("email_verified")).lower() != "true":
        return _denied(request, "unverified_email", email)
    if not security.is_owner_email(email):
        return _denied(request, "not_owner", email)
    if not claims.get("auth_time") or now - float(claims["auth_time"]) > max_age + 60:
        return _denied(request, "stale_google_login", email)
    if security.is_locked(request, email):
        return _denied(request, "locked", email)

    request.session.cycle_key()
    request.session[security.PENDING_KEY] = {"email": email, "at": now}
    security.audit(request, "login.google_ok", email=email)
    return redirect("control:totp")


def _hash_backup(code: str) -> str:
    normalized = "".join(ch for ch in code.lower() if ch.isalnum())
    return hmac.new(settings.SECRET_KEY.encode(), normalized.encode(), hashlib.sha256).hexdigest()


def new_backup_codes(email: str) -> list[str]:
    codes = [f"{secrets.token_hex(4)}-{secrets.token_hex(4)}" for _ in range(10)]
    with transaction.atomic():
        OwnerBackupCode.objects.filter(email=email).delete()
        OwnerBackupCode.objects.bulk_create([OwnerBackupCode(email=email, code_hash=_hash_backup(c)) for c in codes])
    return codes


def check_code(email: str, code: str) -> bool:
    """Authenticator code (replay-protected) or an unused backup code."""
    code = str(code or "").strip()
    with transaction.atomic():
        device = OwnerTOTP.objects.select_for_update().filter(email=email, confirmed_at__isnull=False).first()
        if device:
            step = totp.verify(device.secret, code, last_used_step=device.last_used_step)
            if step:
                device.last_used_step = step
                device.save(update_fields=["last_used_step"])
                return True
        if "-" in code or len(code) > totp.DIGITS:
            used = OwnerBackupCode.objects.select_for_update().filter(
                email=email, code_hash=_hash_backup(code), used_at__isnull=True
            ).update(used_at=timezone.now())
            return bool(used)
    return False


def _finish_login(request, email: str):
    security.reset_failures(request, email)
    security.start_session(request, email)
    security.audit(request, "login.success", email=email)
    security.alert_owners(
        "New sign-in",
        f"{email} signed in to the Postzyo control panel.\nIP: {security.client_ip(request)}\n"
        f"Browser: {request.META.get('HTTP_USER_AGENT', '')}\nTime: {timezone.now():%Y-%m-%d %H:%M %Z}\n\n"
        "If this was not you, rotate your Google password and reset the authenticator on the server.",
    )


@security.panel_public
def totp_view(request):
    pending = _pending(request)
    if not pending:
        return redirect("control:login")
    email = pending["email"]
    device = OwnerTOTP.objects.filter(email=email).first()
    if not device or not device.confirmed_at:
        return redirect("control:enroll")
    error = ""
    if request.method == "POST":
        if security.is_locked(request, email):
            error = "Too many attempts. Try again later."
        elif check_code(email, request.POST.get("code", "")):
            _finish_login(request, email)
            return redirect("control:home")
        else:
            security.note_failure(request, email)
            security.audit(request, "login.code_failed", success=False, email=email)
            error = "That code did not work."
    return render(request, "control/totp.html", {"email": email, "error": error})


@security.panel_public
def enroll_view(request):
    pending = _pending(request)
    if not pending:
        return redirect("control:login")
    email = pending["email"]
    device, _ = OwnerTOTP.objects.get_or_create(email=email, defaults={"secret": totp.new_secret()})
    if device.confirmed_at:
        return redirect("control:totp")
    error = ""
    if request.method == "POST":
        if security.is_locked(request, email):
            error = "Too many attempts. Try again later."
        else:
            step = totp.verify(device.secret, request.POST.get("code", ""))
            if step:
                device.confirmed_at = timezone.now()
                device.last_used_step = step
                device.save(update_fields=["confirmed_at", "last_used_step"])
                codes = new_backup_codes(email)
                security.audit(request, "totp.enrolled", email=email)
                _finish_login(request, email)
                return render(request, "control/backup_codes.html", {"codes": codes})
            security.note_failure(request, email)
            error = "That code did not work. Check the phone's time and try again."
    return render(
        request,
        "control/enroll.html",
        {"email": email, "secret": device.secret, "uri": totp.provisioning_uri(device.secret, email), "error": error},
    )


@security.control_required
def stepup_view(request):
    email = request.control_email
    error = ""
    if request.method == "POST":
        if security.is_locked(request, email):
            error = "Too many attempts. Try again later."
        elif check_code(email, request.POST.get("code", "")):
            security.mark_stepup(request)
            security.audit(request, "stepup.ok")
            nxt = str(request.session.pop("control_stepup_next", "") or "")
            prefix = reverse("control:home")
            return redirect(nxt if nxt.startswith(prefix) and "//" not in nxt else prefix)
        else:
            security.note_failure(request, email)
            security.audit(request, "stepup.failed", success=False)
            error = "That code did not work."
    return render(request, "control/stepup.html", {"error": error})


@require_POST
@security.control_required
def logout_view(request):
    security.audit(request, "logout")
    security.end_session(request)
    return redirect("control:login")
