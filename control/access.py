"""Full-access rules (OWNED BY: grants agent): owner emails and complimentary grants.

Matched by email at check time, so a grant made before the person signs up applies on first sign-in.
Emails are trustworthy here: sign-up is Google-only with a verified email, and users cannot change it.
"""

from django.core.cache import cache
from django.db.models import Max
from django.utils import timezone

from .security import is_owner_email

LIFETIME = "lifetime"
_CACHE_PREFIX = "full_access"
_CACHE_TTL = 300


def _cache_key(email: str) -> str:
    return f"{_CACHE_PREFIX}:{email}"


def clear_cache(email) -> None:
    cache.delete(_cache_key(str(email or "").strip().lower()))


def _grant_end(email: str):
    """LIFETIME, the latest end date over unrevoked grants (may be past), or None. Cached per email."""
    try:
        return _grant_end_uncaught(email)
    except Exception:  # noqa: BLE001 - runs on every request; a lookup error must not 500 the app
        return None


def _grant_end_uncaught(email: str):
    key = _cache_key(email)
    value = cache.get(key)
    if value is None:
        from .models import AccessGrant

        grants = AccessGrant.objects.filter(email__iexact=email, revoked_at__isnull=True)
        if grants.filter(expires_on__isnull=True).exists():
            value = LIFETIME
        else:
            value = grants.aggregate(end=Max("expires_on"))["end"] or ""
        cache.set(key, value, _CACHE_TTL)
    return value or None


def full_access_end(user):
    """LIFETIME or the last day (date) of complimentary access when it is active today; else None."""
    if not getattr(user, "is_authenticated", False):
        return None
    email = str(getattr(user, "email", "") or "").strip().lower()
    if not email:
        return None
    if is_owner_email(email):
        return LIFETIME
    end = _grant_end(email)
    # Compared to today on every call, so a cached end date lapses on time.
    if end == LIFETIME or (end and end >= timezone.localdate()):
        return end
    return None


def has_full_access(user) -> bool:
    return full_access_end(user) is not None
