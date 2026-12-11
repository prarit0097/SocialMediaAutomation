"""Lightweight per-user cache-based throttle for Django views."""

from functools import wraps

from django.conf import settings
from django.core.cache import cache
from django.http import JsonResponse


def _parse_rate(rate: str) -> tuple[int, int]:
    count, period_char = int(rate.split("/")[0]), rate.split("/")[1]
    period = {"s": 1, "m": 60, "h": 3600, "d": 86400}.get(period_char, 60)
    return count, period


def client_ip(request) -> str:
    """Best-effort client IP. Trusts X-Forwarded-For only behind a trusted proxy.

    Each trusted proxy appends the address of its peer. Take the first entry
    in that trusted suffix, which the outermost proxy got from the client.
    TRUSTED_PROXY_HOPS defaults to 2 (host nginx + container nginx on the VPS).
    """
    if getattr(settings, "TRUST_REVERSE_PROXY", False):
        forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
        if forwarded:
            parts = [p.strip() for p in forwarded.split(",") if p.strip()]
            hops = int(getattr(settings, "TRUSTED_PROXY_HOPS", 2) or 0)
            if 0 < hops <= len(parts):
                return parts[-hops]
    return request.META.get("REMOTE_ADDR") or "unknown"


def _atomic_hit(key: str, period: int):
    """Atomically count one hit under *key* and return the new count.

    cache.add creates the counter with its window TTL only if absent; cache.incr is
    atomic on Redis, closing the get-then-set race where a burst slips past the limit.
    Returns None on cache error so callers can fail OPEN (never block real users).
    """
    try:
        cache.add(key, 0, timeout=period)
        return cache.incr(key)
    except ValueError:
        # Key expired between add and incr — recreate the window.
        try:
            cache.add(key, 1, timeout=period)
            return 1
        except Exception:  # noqa: BLE001
            return None
    except Exception:  # noqa: BLE001
        return None


def is_ip_rate_limited(request, scope: str, rate: str) -> bool:
    """Anonymous-safe per-IP limiter. Returns True when OVER the limit.

    Fails OPEN on any cache error so a cache hiccup never locks out real users.
    """
    count, period = _parse_rate(rate)
    key = f"ratelimit:{scope}:{client_ip(request)}"
    hits = _atomic_hit(key, period)
    return hits is not None and hits > count


def _login_fail_keys(request, username: str = "") -> list[str]:
    # Count per IP and per username so a botnet rotating IPs still trips the lockout.
    keys = [f"login_fail:{client_ip(request)}"]
    name = str(username or "").strip().lower()
    if name:
        keys.append(f"login_fail_user:{name}")
    return keys


def _login_fail_limits() -> tuple[int, int]:
    ip_limit = int(getattr(settings, "LOGIN_FAILURE_LIMIT", 10) or 10)
    # The username limit is much higher than the IP limit so a stranger can't
    # cheaply lock a known account (e.g. admin) out with a handful of bad guesses.
    user_limit = int(getattr(settings, "LOGIN_USER_FAILURE_LIMIT", ip_limit * 5) or ip_limit * 5)
    return ip_limit, user_limit


def is_login_locked(request, username: str = "") -> bool:
    ip_limit, user_limit = _login_fail_limits()
    try:
        return any(
            int(cache.get(key, 0) or 0) >= (user_limit if key.startswith("login_fail_user:") else ip_limit)
            for key in _login_fail_keys(request, username)
        )
    except Exception:  # noqa: BLE001
        return False


def note_login_failure(request, username: str = "") -> None:
    window = int(getattr(settings, "LOGIN_FAILURE_WINDOW_SECONDS", 900) or 900)
    for key in _login_fail_keys(request, username):
        _atomic_hit(key, window)


def reset_login_failures(request, username: str = "") -> None:
    try:
        cache.delete_many(_login_fail_keys(request, username))
    except Exception:  # noqa: BLE001
        pass


def throttle_per_user(rate: str, scope: str = ""):
    """Decorator that limits how often an authenticated user can call a view.

    *rate* is ``"<count>/<period>"`` where period is one of ``s``, ``m``, ``h``
    (second, minute, hour).  Example: ``"30/m"`` = 30 requests per minute.

    Uses Django's cache backend for storage — works across gunicorn workers
    when Redis is the cache.
    """
    count, period_char = int(rate.split("/")[0]), rate.split("/")[1]
    period = {"s": 1, "m": 60, "h": 3600, "d": 86400}.get(period_char, 60)

    def decorator(view_func):
        @wraps(view_func)
        def wrapper(request, *args, **kwargs):
            if not request.user.is_authenticated:
                return view_func(request, *args, **kwargs)
            user_id = request.user.pk
            key = f"throttle:{scope or view_func.__name__}:{user_id}"
            hits = _atomic_hit(key, period)
            if hits is not None and hits > count:
                return JsonResponse(
                    {"error": "Too many requests. Please wait a moment and try again."},
                    status=429,
                )
            return view_func(request, *args, **kwargs)
        return wrapper
    return decorator
