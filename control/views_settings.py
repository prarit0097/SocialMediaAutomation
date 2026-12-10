"""Control panel: Settings & API keys. Every change needs step-up and is audit-logged without its value."""

import os

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import path

from . import runtime, security
from .models import RuntimeSetting
from .security import control_required, stepup_required
from .settings_registry import BOOTSTRAP, BY_KEY, ENV_ONLY, GROUPS, REGISTRY, serialize


def mask(value) -> str:
    """Write-only display of a secret: never more than its first and last 4 characters."""
    text = str(value or "")
    if not text:
        return "not set"
    if len(text) < 12:
        return "********"
    return f"{text[:4]}****{text[-4:]}"


def display(entry, value) -> str:
    if entry.secret:
        return mask(value)
    if entry.type == "bool":
        return "On" if value else "Off"
    if entry.type in ("list", "int_list"):
        return ", ".join(str(v) for v in value or []) or "(empty)"
    return str(value) if value not in (None, "") else "(empty)"


def _is_set(name) -> bool:
    return bool(getattr(settings, name, None) or os.environ.get(name))


@control_required
def settings_list(request):
    q = request.GET.get("q", "").strip()
    overridden = dict(RuntimeSetting.objects.values_list("key", "updated_at"))
    groups = {g: [] for g in GROUPS}
    for entry in REGISTRY:
        if q and q.lower() not in f"{entry.key} {entry.label} {entry.group} {entry.help}".lower():
            continue
        groups[entry.group].append({
            "entry": entry,
            "value": display(entry, runtime.get_setting(entry.key)),
            "overridden": entry.key in overridden,
            "updated_at": overridden.get(entry.key),
        })
    readonly = [
        {"key": k, "set": _is_set(k), "kind": "Bootstrap" if k in BOOTSTRAP else "Read at startup"}
        for k in BOOTSTRAP + ENV_ONLY
        if not q or q.lower() in k.lower()
    ]
    return render(request, "control/settings/list.html", {
        "groups": [(g, rows) for g, rows in groups.items() if rows],
        "readonly": readonly,
        "q": q,
    })


@stepup_required
def settings_edit(request, key):
    entry = BY_KEY.get(key)
    if entry is None:  # bootstrap / env-only / unknown keys are never editable
        raise Http404()
    error = ""
    submitted = None
    if request.method == "POST":
        if request.POST.get("action") == "reset":
            runtime.reset_setting(key)
            security.audit(request, "settings.reset", key)
            messages.success(request, f"{entry.label} reset to the .env value.")
            return redirect("control:settings")
        submitted = request.POST.get("value", "")
        if entry.secret and not submitted.strip():
            error = "Enter the new value, or use Reset to go back to the .env value."
        else:
            try:
                runtime.save_setting(key, submitted, by=request.control_email)
            except ValidationError as exc:
                error = " ".join(exc.messages)
            else:
                security.audit(request, "settings.update", key, secret=entry.secret)
                messages.success(request, f"{entry.label} saved." + ("" if entry.live else " Restart the app to apply it."))
                return redirect("control:settings")
        if entry.secret:
            submitted = None  # never echo a submitted secret back into the page
    current = runtime.get_setting(key)
    env = runtime.env_value(key)
    return render(request, "control/settings/edit.html", {
        "entry": entry,
        "current": display(entry, current),
        "env": display(entry, env),
        "form_value": "" if entry.secret else (submitted if submitted is not None else serialize(entry, current) if current is not None else ""),
        "overridden": RuntimeSetting.objects.filter(key=key).first(),
        "error": error,
    }, status=400 if error else 200)


urlpatterns = [
    path("settings/", settings_list, name="settings"),
    path("settings/<str:key>/", settings_edit, name="settings_edit"),
]
