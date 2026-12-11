from django.contrib import admin

from .models import BioPage, PublicAudit


@admin.register(PublicAudit)
class PublicAuditAdmin(admin.ModelAdmin):
    list_display = ("handle", "updated_at")
    search_fields = ("handle",)


@admin.register(BioPage)
class BioPageAdmin(admin.ModelAdmin):
    list_display = ("slug", "user", "is_published", "updated_at")
    search_fields = ("slug", "user__email")
