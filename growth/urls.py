from django.urls import path

from . import views

urlpatterns = [
    path("free-instagram-audit/", views.free_instagram_audit, name="free_instagram_audit"),
    path("free-instagram-audit/<str:handle>/", views.free_instagram_audit_report, name="free_instagram_audit_report"),
    path("free-instagram-audit/<str:handle>/report.pdf", views.free_instagram_audit_pdf, name="free_instagram_audit_pdf"),
    path("dashboard/link-in-bio/", views.link_in_bio_editor, name="link_in_bio"),
    path("@<str:slug>/", views.bio_page, name="bio_page"),
]
