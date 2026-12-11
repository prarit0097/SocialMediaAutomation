from django.conf import settings
from django.db import models


class PublicAudit(models.Model):
    """Latest free audit of a public Instagram Business/Creator handle (public data only)."""

    handle = models.CharField(max_length=30, unique=True)
    data = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at"]

    def __str__(self) -> str:
        return f"@{self.handle}"


class BioPage(models.Model):
    THEME_CHOICES = [
        ("sunrise", "Sunrise"),
        ("ocean", "Ocean"),
        ("forest", "Forest"),
        ("midnight", "Midnight"),
        ("blush", "Blush"),
    ]
    MAX_LINKS = 10

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="bio_page")
    slug = models.CharField(max_length=30, unique=True)
    display_name = models.CharField(max_length=60)
    bio = models.CharField(max_length=300, blank=True)
    theme = models.CharField(max_length=20, choices=THEME_CHOICES, default="sunrise")
    links = models.JSONField(default=list, blank=True)  # [{"title": str, "url": str}]
    is_published = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return f"@{self.slug}"
