from django.conf import settings
from django.contrib import admin
from django.contrib.admin.forms import AdminAuthenticationForm
from django.urls import include, path
from django.views.generic import RedirectView

from accounts.seo import robots_txt, sitemap_xml
from accounts.views import AdminLoginView, landing_page
from core.media_views import serve_media

urlpatterns = [
    path(f"{settings.CONTROL_PANEL_PATH}/", include("control.urls")),
    path("favicon.ico", RedirectView.as_view(url=f"{settings.STATIC_URL}favicon.svg", permanent=False)),
    path("robots.txt", robots_txt, name="robots"),
    path("sitemap.xml", sitemap_xml, name="sitemap"),
    path("", landing_page, name="landing"),
    path("", include("growth.urls")),
    path("", include("accounts.urls")),
    path("auth/", include("integrations.auth_urls")),
    path("api/", include("integrations.api_urls")),
    path("api/", include("publishing.urls")),
    path("api/", include("planning.urls")),
    path("api/", include("analytics.urls")),
    path("dashboard/", include(("dashboard.urls", "dashboard"), namespace="dashboard")),
]

if settings.DJANGO_ADMIN_ENABLED:
    urlpatterns = [
        # Admin login goes through the app login view so the brute-force lockout applies here too.
        path(
            "admin/login/",
            AdminLoginView.as_view(authentication_form=AdminAuthenticationForm, redirect_authenticated_user=False),
            name="admin_login",
        ),
        path("admin/", admin.site.urls),
    ] + urlpatterns

if settings.DEBUG:
    media_prefix = settings.MEDIA_URL.lstrip("/")
    urlpatterns += [
        path(f"{media_prefix}<path:path>", serve_media, name="serve_media"),
    ]
