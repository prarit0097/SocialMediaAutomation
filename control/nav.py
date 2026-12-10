"""Sidebar of the control panel. A section shows only once its URL exists."""

from django.conf import settings
from django.urls import NoReverseMatch, reverse

SECTIONS = (
    ("Overview", (("home", "Dashboard"),)),
    ("Customers", (("users", "Users"), ("grants", "Free access"), ("orders", "Orders & payments"), ("leads", "Leads"))),
    ("Site", (("pages", "Pages & maintenance"), ("texts", "Page text"), ("legal", "Legal pages"), ("blog", "Blog"))),
    ("Operations", (("connected", "Connected accounts"), ("posts", "Posts queue"), ("system", "System health"))),
    ("Configuration", (("settings", "Settings & keys"), ("security", "Security"), ("audit", "Audit log"))),
)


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
            links.append({"name": name, "label": label, "url": url, "active": active})
        if links:
            groups.append({"title": title, "links": links})
    return {"control_nav": groups}
