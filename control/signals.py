"""Signal hooks for the control panel. Feature modules register their receivers here."""

from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from .models import AccessGrant


# ---- grants: drop the cached full-access answer when a grant changes -------------

@receiver(post_save, sender=AccessGrant)
@receiver(post_delete, sender=AccessGrant)
def _clear_full_access_cache(sender, instance, **kwargs):
    from .access import clear_cache

    clear_cache(instance.email)
