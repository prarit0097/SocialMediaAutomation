"""Control panel: pages on/off, maintenance mode, signups switch and announcement banner."""

from django.contrib import messages
from django.shortcuts import redirect, render
from django.urls import path

from . import security, site
from .security import stepup_required


def _clean_link(value: str) -> str:
    value = value.strip()[:500]
    # Only site-relative or http(s) links; blocks javascript: and friends.
    return value if value.startswith(("/", "https://", "http://")) and not value.startswith("//") else ""


def _when(value: str) -> str:
    dt = site.parse_when(value.strip())
    return dt.isoformat() if dt else ""


def _apply(request, cfg) -> str:
    """Apply one POSTed form to cfg; return an error message or ''."""
    action = request.POST.get("action", "")
    p = request.POST
    if action == "pages":
        live = set(p.getlist("live"))  # ticked boxes = live pages
        disabled = sorted(n for n in site.PAGES if n not in live)
        security.audit(request, "pages.toggle", "pages",
                       disabled=disabled, was=cfg["disabled"])
        cfg["disabled"] = disabled
    elif action == "maintenance":
        cfg["maintenance"] = {"on": p.get("on") == "1", "message": p.get("message", "").strip()[:1000],
                              "until": _when(p.get("until", ""))}
        security.audit(request, "pages.maintenance", "maintenance",
                       on=cfg["maintenance"]["on"], until=cfg["maintenance"]["until"])
    elif action == "signups":
        cfg["signups_open"] = p.get("open") == "1"
        security.audit(request, "pages.signups", "signups", open=cfg["signups_open"])
    elif action == "banner":
        text = p.get("text", "").strip()[:500]
        on = p.get("on") == "1"
        if on and not text:
            return "The banner needs some text before it can be turned on."
        cfg["banner"] = {
            "on": on,
            "text": text,
            "style": p.get("style") if p.get("style") in site.BANNER_STYLES else "info",
            "audience": p.get("audience") if p.get("audience") in site.BANNER_AUDIENCES else "both",
            "link": _clean_link(p.get("link", "")),
            "link_text": p.get("link_text", "").strip()[:60],
            "starts": _when(p.get("starts", "")),
            "ends": _when(p.get("ends", "")),
        }
        security.audit(request, "pages.banner", "banner", on=on, audience=cfg["banner"]["audience"],
                       starts=cfg["banner"]["starts"], ends=cfg["banner"]["ends"])
    else:
        return "Unknown action."
    return ""


def _local_input(value: str) -> str:
    """Stored ISO -> value for <input type=datetime-local> in the site time zone."""
    from django.utils import timezone

    dt = site.parse_when(value)
    return timezone.localtime(dt).strftime("%Y-%m-%dT%H:%M") if dt else ""


@stepup_required
def pages(request):
    cfg = site.get_config()
    if request.method == "POST":
        error = _apply(request, cfg)
        if error:
            messages.error(request, error)
        else:
            site.save_config(cfg, request.control_email)
            messages.success(request, "Saved. The change is live.")
        return redirect("control:pages")
    rows = [{"name": n, "label": label, "kind": kind, "off": n in cfg["disabled"]}
            for n, (label, kind) in site.PAGES.items()]
    return render(request, "control/pages/index.html", {
        "cfg": cfg,
        "public_pages": [r for r in rows if r["kind"] == "public"],
        "app_pages": [r for r in rows if r["kind"] == "app"],
        "until_input": _local_input(cfg["maintenance"].get("until")),
        "starts_input": _local_input(cfg["banner"].get("starts")),
        "ends_input": _local_input(cfg["banner"].get("ends")),
        "preview_banner": cfg["banner"] if cfg["banner"].get("text") else None,
        "banner_live": bool(site.active_banner(type("R", (), {"path": "/"})(), cfg)
                            or site.active_banner(type("R", (), {"path": "/dashboard/"})(), cfg)),
        "styles": site.BANNER_STYLES,
        "audiences": site.BANNER_AUDIENCES,
    })


urlpatterns = [path("pages/", pages, name="pages")]
