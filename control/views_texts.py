"""Control panel: edit the visible text of the public pages ({% sitetext %} keys)."""

import re
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.shortcuts import redirect, render
from django.urls import NoReverseMatch, path, reverse

from . import security
from .models import ContentOverride
from .security import control_required, stepup_required
from .templatetags import sitetext

MAX_LEN = 5000
BLOCK_RE = re.compile(r'\{%\s*sitetext\s+"([\w.\-]+)"\s*%\}(.*?)\{%\s*endsitetext\s*%\}', re.S)
VALUE_RE = re.compile(r'\{%\s*sitetext_value\s+"([\w.\-]+)"\s+"([^"]*)"\s*%\}')
VAR_RE = re.compile(r"\{\{\s*([\w.]+)\s*\}\}")

# Group (first key segment) -> (label, URL name of a page that shows it).
GROUPS = {
    "landing": ("Home page", "landing"),
    "pricing": ("Pricing", "pricing"),
    "help": ("Help", "help"),
    "login": ("Log in", "login"),
    "signup": ("Sign up", "signup"),
    "assistant": ("Home page assistant", "landing"),
    "header": ("Site header", "landing"),
    "breadcrumb": ("Breadcrumb", "pricing"),
    "seo": ("Page titles & descriptions", "landing"),
}


@lru_cache(maxsize=1)
def discover_keys() -> dict:
    """key -> default text, found by scanning the templates (cached for the process lifetime)."""
    from accounts.seo import PUBLIC_PAGES

    found = {}
    for base in [Path(d) for d in settings.TEMPLATES[0].get("DIRS", [])]:
        for file in sorted(base.rglob("*.html")):
            if "control" in file.relative_to(base).parts:
                continue
            text = file.read_text(encoding="utf-8-sig")
            for key, default in BLOCK_RE.findall(text):
                found.setdefault(key, VAR_RE.sub(r"{\1}", default.strip()))
            for key, default in VALUE_RE.findall(text):
                found.setdefault(key, default)
    for route, page in PUBLIC_PAGES.items():
        found.setdefault(f"seo.{route}.title", page.title)
        found.setdefault(f"seo.{route}.description", page.description)
    return found


def _overrides() -> dict:
    return {
        row.key[5:]: row
        for row in ContentOverride.objects.filter(key__startswith="text:")
    }


def _page_url(group: str) -> str:
    try:
        return reverse(GROUPS.get(group, ("", "landing"))[1])
    except NoReverseMatch:
        return ""


@control_required
def texts(request):
    keys = discover_keys()
    overrides = _overrides()
    q = request.GET.get("q", "").strip()
    group = request.GET.get("page", "") if q else request.GET.get("page", "landing")
    rows = []
    for key, default in keys.items():
        g = key.split(".", 1)[0]
        row = overrides.get(key)
        value = str((row.data or {}).get("value", "")) if row else ""
        if group and g != group:
            continue
        if q and q.lower() not in f"{key} {default} {value}".lower():
            continue
        rows.append({"key": key, "default": default, "value": value, "row": row if value else None})
    groups = [
        {"id": g, "label": label, "count": sum(1 for k in keys if k.split(".", 1)[0] == g), "active": g == group}
        for g, (label, _) in GROUPS.items()
    ]
    return render(request, "control/texts/index.html", {
        "rows": rows,
        "groups": groups,
        "q": q,
        "group": group,
        "page_url": _page_url(group) if group else "",
        "total": len(keys),
        "overridden": sum(1 for k, r in overrides.items() if (r.data or {}).get("value")),
        "max_len": MAX_LEN,
    })


@stepup_required
def texts_save(request):
    if request.method != "POST":
        return redirect("control:texts")
    key = request.POST.get("key", "")
    back = reverse("control:texts") + "?" + urlencode(
        {k: request.POST.get(k, "") for k in ("page", "q") if request.POST.get(k)}
    )
    if key not in discover_keys():
        messages.error(request, "Unknown text key.")
        return redirect(back)
    value = request.POST.get("value", "").replace("\r\n", "\n").strip()
    if request.POST.get("action") == "reset" or not value:
        deleted, _ = ContentOverride.objects.filter(key=f"text:{key}").delete()
        sitetext.invalidate()
        if deleted:
            security.audit(request, "texts.reset", key)
        messages.success(request, f"“{key}” is back to the default text.")
    elif len(value) > MAX_LEN:
        messages.error(request, f"Text is too long (max {MAX_LEN} characters).")
    else:
        ContentOverride.objects.update_or_create(
            key=f"text:{key}", defaults={"data": {"value": value}, "updated_by": request.control_email}
        )
        sitetext.invalidate()
        security.audit(request, "texts.update", key, length=len(value))
        messages.success(request, f"Saved “{key}”.")
    return redirect(f"{back}#t-{key}")


urlpatterns = [
    path("texts/", texts, name="texts"),
    path("texts/save/", texts_save, name="texts_save"),
]
