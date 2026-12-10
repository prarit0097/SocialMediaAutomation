from django.urls import path

from . import (
    auth_views,
    views_audit,
    views_content,
    views_grants,
    views_home,
    views_ops,
    views_pages,
    views_security_admin,
    views_settings,
    views_texts,
    views_users,
)

app_name = "control"

urlpatterns = [
    path("signin/", auth_views.login_view, name="login"),
    path("signin/google/", auth_views.google_start, name="google_start"),
    path("signin/code/", auth_views.totp_view, name="totp"),
    path("signin/setup/", auth_views.enroll_view, name="enroll"),
    path("confirm/", auth_views.stepup_view, name="stepup"),
    path("signout/", auth_views.logout_view, name="logout"),
]
for _module in (
    views_home,
    views_settings,
    views_grants,
    views_users,
    views_pages,
    views_texts,
    views_content,
    views_ops,
    views_security_admin,
    views_audit,
):
    urlpatterns += _module.urlpatterns
