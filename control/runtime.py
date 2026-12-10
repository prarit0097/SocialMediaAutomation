"""Panel-set overrides of Django settings, applied live in every process.

Overrides live in RuntimeSetting (encrypted). Each process copies them onto django.conf.settings with
setattr, so all existing `settings.X` reads see them. A version token in the shared cache changes on
every save; a process re-reads the table only when the token differs from the one it last loaded
(one cache read per request / Celery task). The value a key had before the first override (the .env
value) is kept per process so "Reset" can put it back.
"""

import logging
import uuid

from django.conf import settings
from django.core.cache import cache

from .settings_registry import BY_KEY, parse, serialize

logger = logging.getLogger("control")

VERSION_KEY = "control:runtime_settings_version"
_MISSING = object()
_UNLOADED = object()

_loaded_version = _UNLOADED
_applied: set[str] = set()  # keys this process has overridden
_original: dict[str, object] = {}  # key -> value before the first override (or _MISSING)


def _current_version():
    try:
        return cache.get(VERSION_KEY)
    except Exception:  # noqa: BLE001 - cache down: keep what we have
        return _loaded_version


def _load_overrides() -> dict[str, object] | None:
    from django.db import DatabaseError

    from .models import RuntimeSetting

    try:
        rows = list(RuntimeSetting.objects.filter(key__in=list(BY_KEY)).values_list("key", "value"))
    except DatabaseError:  # table missing (migrate) / DB not ready
        return None
    except Exception:  # noqa: BLE001 - e.g. undecryptable values: never break requests
        logger.exception("runtime settings load failed")
        return None
    overrides = {}
    for key, raw in rows:
        try:
            overrides[key] = parse(BY_KEY[key], raw)
        except Exception:  # noqa: BLE001 - a bad stored row falls back to .env
            logger.warning("ignoring invalid runtime setting %s", key)
    return overrides


def refresh(force: bool = False) -> None:
    """Apply the current overrides to this process if they changed since the last load."""
    global _loaded_version
    version = _current_version()
    if not force and version == _loaded_version:
        return
    overrides = _load_overrides()
    if overrides is None:
        return
    for key, value in overrides.items():
        if key not in _original:
            _original[key] = getattr(settings, key, _MISSING)
        setattr(settings, key, value)
        _applied.add(key)
    for key in list(_applied - overrides.keys()):
        original = _original.pop(key, _MISSING)
        if original is _MISSING:
            try:
                delattr(settings, key)
            except AttributeError:
                pass
        else:
            setattr(settings, key, original)
        _applied.discard(key)
    _loaded_version = version


def _bump() -> None:
    try:
        cache.set(VERSION_KEY, uuid.uuid4().hex, None)
    except Exception:  # noqa: BLE001
        logger.exception("runtime settings version bump failed")
    refresh(force=True)


def get_setting(name, default=None):
    """The panel override when one exists, else the Django (.env) setting, else the registry default.

    Requests and Celery tasks are refreshed by the middleware / task_prerun hook; other code paths
    (shell, management commands) load the overrides once here."""
    if _loaded_version is _UNLOADED:
        refresh()
    entry = BY_KEY.get(name)
    fallback = entry.default if entry is not None and entry.default is not None else default
    return getattr(settings, name, fallback)


def env_value(name):
    """The value from settings.py / .env, ignoring any panel override."""
    refresh()
    if name in _applied:
        original = _original.get(name, _MISSING)
    else:
        original = getattr(settings, name, _MISSING)
    if original is _MISSING:
        entry = BY_KEY.get(name)
        return entry.default if entry else None
    return original


def has_override(name) -> bool:
    from .models import RuntimeSetting

    return RuntimeSetting.objects.filter(key=name).exists()


def save_setting(name: str, raw, by: str = "") -> object:
    """Validate and store an override. Raises KeyError for non-editable keys, ValidationError for bad input."""
    from .models import RuntimeSetting

    entry = BY_KEY[name]
    value = parse(entry, raw)
    RuntimeSetting.objects.update_or_create(key=name, defaults={"value": serialize(entry, value), "updated_by": by})
    _bump()
    return value


def reset_setting(name: str) -> None:
    from .models import RuntimeSetting

    BY_KEY[name]  # noqa: B018 - only registry keys
    RuntimeSetting.objects.filter(key=name).delete()
    _bump()


class RuntimeSettingsMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response
        # Runs before SecurityMiddleware.__init__ (Django builds the chain in reverse), so the
        # restart-required header settings pick up overrides on process start.
        try:
            refresh()
        except Exception:  # noqa: BLE001
            logger.exception("runtime settings startup load failed")

    def __call__(self, request):
        try:
            refresh()
        except Exception:  # noqa: BLE001 - never block a request on the override layer
            logger.exception("runtime settings refresh failed")
        return self.get_response(request)
