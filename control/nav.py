"""Sidebar of the control panel. A section shows only once its URL exists."""

from django.conf import settings
from django.urls import NoReverseMatch, reverse
from django.utils.safestring import mark_safe

SECTIONS = (
    ("Overview", (("home", "Dashboard"),)),
    ("Customers", (("users", "Users"), ("grants", "Free access"), ("orders", "Orders & payments"), ("leads", "Leads"))),
    ("Site", (("pages", "Pages & maintenance"), ("texts", "Page text"), ("legal", "Legal pages"), ("blog", "Blog"))),
    ("Operations", (("connected", "Connected accounts"), ("posts", "Posts queue"), ("system", "System health"))),
    ("Configuration", (("settings", "Settings & keys"), ("security", "Security"), ("audit", "Audit log"))),
)

# Inner markup of 24x24 stroke icons (constants, safe to mark_safe). Rendered inside <svg class="ctl-icon">.
ICONS = {
    "home": '<rect x="3" y="3" width="7" height="9" rx="1.5"/><rect x="14" y="3" width="7" height="5" rx="1.5"/><rect x="14" y="12" width="7" height="9" rx="1.5"/><rect x="3" y="16" width="7" height="5" rx="1.5"/>',
    "users": '<circle cx="9" cy="8" r="3.5"/><path d="M2.5 20c.6-3.4 3.3-5.5 6.5-5.5s5.9 2.1 6.5 5.5"/><path d="M16 4.6a3.5 3.5 0 0 1 0 6.8M18.5 14.8c1.7.8 2.8 2.6 3 5.2"/>',
    "grants": '<rect x="3" y="8" width="18" height="4" rx="1"/><path d="M5 12v8a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-8M12 8v13"/><path d="M12 8C10.5 4.5 7 4 6.5 6S9 8 12 8c3 0 6-.5 5.5-2.5S13.5 4.5 12 8Z"/>',
    "orders": '<rect x="2.5" y="5" width="19" height="14" rx="2"/><path d="M2.5 10h19M6.5 15h4"/>',
    "leads": '<path d="M3 13.5 5.6 5.4A2 2 0 0 1 7.5 4h9a2 2 0 0 1 1.9 1.4L21 13.5V18a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2Z"/><path d="M3 13.5h5l1.5 2.5h5l1.5-2.5h5"/>',
    "pages": '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 9h18M9 9v11"/>',
    "texts": '<path d="M4 7V5h16v2M9 19h6M12 5v14"/>',
    "legal": '<path d="M12 3v18M7 21h10M5 7h14"/><path d="m5 7-3 7a3.5 3.5 0 0 0 6 0Z"/><path d="m19 7-3 7a3.5 3.5 0 0 0 6 0Z"/>',
    "blog": '<path d="M4 20h4L19.5 8.5a2.1 2.1 0 0 0-3-3L5 17Z"/><path d="m14.5 7.5 3 3M13 20h7"/>',
    "connected": '<path d="M10 14a4.5 4.5 0 0 0 6.4 0l3-3a4.5 4.5 0 0 0-6.4-6.4l-1 1"/><path d="M14 10a4.5 4.5 0 0 0-6.4 0l-3 3a4.5 4.5 0 0 0 6.4 6.4l1-1"/>',
    "posts": '<path d="M21.5 2.5 11 13"/><path d="m21.5 2.5-6.5 19-4-8.5-8.5-4Z"/>',
    "system": '<path d="M3 12h4l3-8 4 16 3-8h4"/>',
    "settings": '<path d="M4 6h10M18 6h2M4 12h4M12 12h8M4 18h12M20 18h0"/><circle cx="16" cy="6" r="2"/><circle cx="10" cy="12" r="2"/><circle cx="18" cy="18" r="2"/>',
    "security": '<path d="M12 3 4.5 6v5.5c0 4.6 3.1 8.4 7.5 9.5 4.4-1.1 7.5-4.9 7.5-9.5V6Z"/><path d="m9 12 2 2 4-4"/>',
    "audit": '<path d="M8 4h11a1 1 0 0 1 1 1v12a3 3 0 0 1-3 3H7"/><path d="M8 4a3 3 0 0 0-3 3v10a3 3 0 1 0 6 0v-1h9"/><path d="M11 8.5h6M11 12h4"/>',
}
DEFAULT_ICON = '<circle cx="12" cy="12" r="8"/>'


def _initials(email: str) -> str:
    local = (email or "").split("@")[0]
    letters = [c for c in local if c.isalpha()]
    return "".join(letters[:2]).upper() or "?"


def nav(request):
    prefix = f"/{settings.CONTROL_PANEL_PATH}/"
    if not request.path.startswith(prefix):
        return {}
    groups = []
    for title, items in SECTIONS:
        links = []
        for name, label in items:
            try:
                url = reverse(f"control:{name}")
            except NoReverseMatch:
                continue
            active = request.path == url if name == "home" else request.path.startswith(url)
            icon = mark_safe(ICONS.get(name, DEFAULT_ICON))
            links.append({"name": name, "label": label, "url": url, "active": active, "icon": icon})
        if links:
            groups.append({"title": title, "links": links, "active": any(link["active"] for link in links)})
    email = getattr(request, "control_email", "")
    return {
        "control_nav": groups,
        "control_initials": _initials(email),
        "control_env": "Development" if settings.DEBUG else "Production",
        "control_idle_seconds": getattr(settings, "CONTROL_IDLE_SECONDS", 900),
    }
