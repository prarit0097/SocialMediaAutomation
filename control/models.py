from django.db import models

from core.fields import EncryptedTextField


class OwnerTOTP(models.Model):
    """Authenticator-app secret for one owner email (the second factor of panel login)."""

    email = models.EmailField(unique=True)
    secret = EncryptedTextField()
    confirmed_at = models.DateTimeField(null=True, blank=True)
    # Highest 30s time-step already accepted: blocks replay of a code within its window.
    last_used_step = models.BigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"OwnerTOTP({self.email})"


class OwnerBackupCode(models.Model):
    """One-time recovery code (stored only as a hash) for when the phone is lost."""

    email = models.EmailField(db_index=True)
    code_hash = models.CharField(max_length=128)
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class AuditLog(models.Model):
    """Append-only record of every panel sign-in attempt and every change made from the panel."""

    at = models.DateTimeField(auto_now_add=True, db_index=True)
    actor_email = models.CharField(max_length=254, blank=True, db_index=True)
    action = models.CharField(max_length=80, db_index=True)
    target = models.CharField(max_length=255, blank=True)
    details = models.JSONField(default=dict, blank=True)
    ip = models.CharField(max_length=64, blank=True)
    user_agent = models.CharField(max_length=255, blank=True)
    success = models.BooleanField(default=True)

    class Meta:
        ordering = ("-at", "-id")

    def __str__(self):
        return f"{self.at:%Y-%m-%d %H:%M} {self.actor_email} {self.action} {self.target}"


class RuntimeSetting(models.Model):
    """A panel-set override of a Django setting. Secret values are encrypted at rest."""

    key = models.CharField(max_length=100, unique=True)
    value = EncryptedTextField(blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.CharField(max_length=254, blank=True)

    def __str__(self):
        return self.key


class AccessGrant(models.Model):
    """Complimentary full-plan access for an email, for a period or for life (expires_on=None)."""

    email = models.EmailField(db_index=True)
    expires_on = models.DateField(null=True, blank=True, help_text="Empty means lifetime.")
    note = models.CharField(max_length=255, blank=True)
    created_by = models.CharField(max_length=254, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.CharField(max_length=254, blank=True)

    class Meta:
        ordering = ("-created_at", "-id")

    def __str__(self):
        return f"AccessGrant({self.email}, {self.expires_on or 'lifetime'})"


class ContentOverride(models.Model):
    """Panel-edited content for a public page, keyed like 'text:landing.hero_title',
    'legal:privacy_policy' or 'blog:<slug>'. The code's built-in content is the fallback."""

    key = models.CharField(max_length=200, unique=True)
    data = models.JSONField(default=dict, blank=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.CharField(max_length=254, blank=True)

    def __str__(self):
        return self.key
