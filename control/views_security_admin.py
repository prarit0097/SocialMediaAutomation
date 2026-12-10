"""Control panel: Security page for the signed-in owner.

Authenticator status, backup codes, re-enrollment (needs a code from the CURRENT device), recent sign-ins and
failures, lockouts, "sign out everywhere", and the effective security settings (read-only: they live in .env).
Every POST needs a fresh step-up.
"""

import time

from django.conf import settings
from django.contrib import messages
from django.shortcuts import redirect, render
from django.urls import path
from django.utils import timezone

from . import security, totp
from .auth_views import backup_codes_left, check_code, new_backup_codes
from .models import AuditLog, OwnerTOTP
from .security import stepup_required

REENROLL_KEY = "control_reenroll"
REENROLL_TTL_SECONDS = 600


def _effective_settings() -> list[tuple[str, str]]:
    allow = [ip for ip in getattr(settings, "CONTROL_IP_ALLOWLIST", []) if str(ip).strip()]
    return [
        ("Owner accounts", ", ".join(sorted(security.owner_emails()))),
        ("Idle sign-out", f"{settings.CONTROL_IDLE_SECONDS // 60} min"),
        ("Longest session", f"{settings.CONTROL_MAX_SESSION_SECONDS // 3600} h"),
        ("Step-up window", f"{settings.CONTROL_STEPUP_SECONDS // 60} min"),
        ("Google re-login required within", f"{settings.CONTROL_GOOGLE_MAX_AGE // 60} min"),
        ("Lockout", f"after {settings.CONTROL_MAX_FAILURES} failures, for {settings.CONTROL_LOCKOUT_SECONDS // 60} min"),
        ("IP allowlist", ", ".join(allow) if allow else "Off (any IP)"),
        ("Bind session to IP", "On" if settings.CONTROL_BIND_IP else "Off"),
        ("Sign-in email alerts", "On" if settings.CONTROL_LOGIN_ALERTS else "Off"),
    ]


def _render(request, **extra):
    email = request.control_email
    ctx = {
        "device": OwnerTOTP.objects.filter(email=email).first(),
        "codes_left": backup_codes_left(email),
        "signins": AuditLog.objects.filter(actor_email=email, action="login.success")[:10],
        "failures": AuditLog.objects.filter(success=False)[:20],
        "lockouts": security.list_lockouts(extra_ips=[security.client_ip(request)]),
        "effective": _effective_settings(),
        "reenroll": None,
    }
    ctx.update(extra)
    return render(request, "control/security/index.html", ctx)


def _reenroll_pending(request):
    data = request.session.get(REENROLL_KEY)
    if not isinstance(data, dict) or data.get("email") != request.control_email:
        return None
    if time.time() - float(data.get("at", 0)) > REENROLL_TTL_SECONDS:
        return None
    return data


@stepup_required
def security_view(request):
    email = request.control_email
    if request.method != "POST":
        return _render(request)
    action = request.POST.get("action", "")

    if action == "regen_codes":
        codes = new_backup_codes(email)
        security.audit(request, "security.backup_codes_regenerated", email)
        security.alert_owners("Backup codes replaced", f"New backup codes were generated for {email}; the old ones no longer work.")
        return render(request, "control/security/codes.html", {"codes": codes})

    if action == "reenroll_start":
        # Holding an owner's Google session + panel session is not enough: prove the current phone too.
        if not security.consume_attempt(request, email):
            messages.error(request, "Too many attempts. Try again later.")
        elif check_code(email, request.POST.get("current_code", ""), allow_backup=False):
            security.reset_failures(request, email)
            secret = totp.new_secret()
            request.session[REENROLL_KEY] = {"email": email, "secret": secret, "at": time.time()}
            security.audit(request, "security.reenroll_started", email)
            return _render(request, reenroll={"secret": secret, "uri": totp.provisioning_uri(secret, email)})
        else:
            security.audit(request, "security.reenroll_failed", email, success=False, step="current_code")
            messages.error(request, "That code from your current Authenticator did not work.")
        return redirect("control:security")

    if action == "reenroll_confirm":
        pending = _reenroll_pending(request)
        if not pending:
            messages.error(request, "Re-enrollment expired. Start again.")
            return redirect("control:security")
        step = totp.verify(pending["secret"], request.POST.get("code", ""))
        if not step:
            security.audit(request, "security.reenroll_failed", email, success=False, step="new_code")
            uri = totp.provisioning_uri(pending["secret"], email)
            return _render(request, reenroll={"secret": pending["secret"], "uri": uri, "error": True})
        OwnerTOTP.objects.update_or_create(
            email=email, defaults={"secret": pending["secret"], "confirmed_at": timezone.now(), "last_used_step": step}
        )
        request.session.pop(REENROLL_KEY, None)
        codes = new_backup_codes(email)
        security.signout_everywhere(request, email)  # other browsers must sign in with the new device
        security.audit(request, "security.reenrolled", email)
        security.alert_owners("Authenticator replaced", f"The Authenticator app for {email} was replaced from the control panel.")
        return render(request, "control/security/codes.html", {"codes": codes, "reenrolled": True})

    if action == "unlock":
        kind, value = request.POST.get("kind", ""), request.POST.get("value", "").strip()
        if kind == "email" and not security.is_owner_email(value):
            kind = ""
        if security.clear_lockout(kind, value):
            security.audit(request, "security.unlock", f"{kind}:{value}")
            messages.success(request, f"Unlocked {value}.")
        return redirect("control:security")

    if action == "signout_all":
        security.signout_everywhere(request, email)
        messages.success(request, "Signed out of the panel on every other browser.")
        return redirect("control:security")

    return redirect("control:security")


urlpatterns = [path("security/", security_view, name="security")]
