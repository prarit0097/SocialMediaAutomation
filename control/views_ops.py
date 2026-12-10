"""Control panel: operations (connected accounts, posts queue, system health)."""

import logging
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import datetime
from pathlib import Path

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db import connection, transaction
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path
from django.utils import timezone
from django.views.decorators.http import require_POST

from core.constants import INSTAGRAM, PLATFORM_CHOICES, POST_STATUS_PENDING
from integrations.models import ConnectedAccount, MetaUserToken
from integrations.services import TOKEN_HEALTH_CACHE_KEY
from integrations.sync_state import SYNC_STATUS_TTL, build_account_sync_state, resync_cache_key
from publishing.models import CANCELLED, DELIVERY_STATUSES, ScheduledPost

from .models import AuditLog
from .runtime import get_setting
from .security import audit, control_required, stepup_required

logger = logging.getLogger("control")

PAGE_SIZE = 50
PROBE_TIMEOUT_SECONDS = 4


def _page(request, qs):
    return Paginator(qs, PAGE_SIZE).get_page(request.GET.get("page"))


def _query_without_page(request):
    params = request.GET.copy()
    params.pop("page", None)
    return params.urlencode()


# ---- connected accounts -------------------------------------------------------

@control_required
def connected(request):
    qs = ConnectedAccount.objects.select_related("user").order_by("-updated_at")
    q = request.GET.get("q", "").strip()
    platform = request.GET.get("platform", "")
    health = request.GET.get("health", "")
    if q:
        qs = qs.filter(Q(user__email__icontains=q) | Q(page_name__icontains=q) | Q(page_id=q))
    if platform:
        qs = qs.filter(platform=platform)
    now = timezone.now()
    healthy = Q(is_active=True) & (Q(token_expires_at__isnull=True) | Q(token_expires_at__gt=now))
    if health == "healthy":
        qs = qs.filter(healthy)
    elif health == "broken":
        qs = qs.exclude(healthy)
    page = _page(request, qs)
    for account in page:
        account.health = build_account_sync_state(account, account.user_id)
    return render(request, "control/ops/connected.html", {
        "page": page, "q": q, "platform": platform, "health": health,
        "platforms": PLATFORM_CHOICES, "query": _query_without_page(request),
    })


@stepup_required
@require_POST
def connected_resync(request, pk):
    account = get_object_or_404(ConnectedAccount.objects.select_related("user"), pk=pk)
    credential = MetaUserToken.objects.filter(user_id=account.user_id).first()
    if not credential or not credential.access_token:
        audit(request, "ops.account_resync", account.pk, success=False, user_id=account.user_id, reason="no_user_token")
        messages.error(request, "This user has no stored Meta token. They need to reconnect from the app.")
        return redirect("control:connected")
    # Same enqueue the reconnect flow uses (integrations.views.meta_callback).
    from integrations.tasks import resync_page_tokens_task

    # "pending" first: a fast worker may finish before .delay() returns and must not be overwritten.
    try:
        cache.set(resync_cache_key(account.user_id, credential.generation), {"status": "pending"}, timeout=SYNC_STATUS_TTL)
    except Exception:  # noqa: BLE001 - only the status badge is lost; the resync itself can still be queued
        logger.warning("control: resync status cache write failed user_id=%s", account.user_id)
    try:
        resync_page_tokens_task.delay(account.user_id, str(credential.generation))
    except Exception:  # noqa: BLE001 - broker down
        logger.exception("control: token resync enqueue failed user_id=%s", account.user_id)
        audit(request, "ops.account_resync", account.pk, success=False, user_id=account.user_id, reason="enqueue_failed")
        messages.error(request, "Could not queue the resync (task queue unavailable).")
        return redirect("control:connected")
    audit(request, "ops.account_resync", account.pk, user_id=account.user_id)
    messages.success(request, f"Token resync queued for {account.user.email}.")
    return redirect("control:connected")


@stepup_required
@require_POST
def connected_deactivate(request, pk):
    account = get_object_or_404(ConnectedAccount, pk=pk)
    if request.POST.get("confirm") != "yes":
        messages.error(request, "Tick the confirm box to deactivate this account.")
        return redirect("control:connected")
    changed = ConnectedAccount.objects.filter(pk=pk, is_active=True).update(
        is_active=False, token_expires_at=None, updated_at=timezone.now(),
    )
    if changed:
        cache.delete_many([f"accounts_list_v1:{account.user_id}", f"{TOKEN_HEALTH_CACHE_KEY}:{account.user_id}"])
    audit(request, "ops.account_deactivate", account.pk, success=bool(changed), user_id=account.user_id,
          platform=account.platform)
    if changed:
        messages.success(request, f"Deactivated {account.page_name}. The user must reconnect to use it again.")
    else:
        messages.error(request, "That account was already inactive.")
    return redirect("control:connected")


# ---- posts queue --------------------------------------------------------------

@control_required
def posts(request):
    qs = ScheduledPost.objects.select_related("account", "owner").order_by("-scheduled_for")
    status = request.GET.get("status", "")
    user = request.GET.get("user", "").strip()
    day = request.GET.get("date", "")
    if status:
        qs = qs.filter(status=status)
    if user:
        qs = qs.filter(Q(owner__email__icontains=user) | Q(account__page_name__icontains=user))
    if day:
        try:
            qs = qs.filter(scheduled_for__date=datetime.strptime(day, "%Y-%m-%d").date())
        except ValueError:
            day = ""
    counts = dict(ScheduledPost.objects.order_by().values_list("status").annotate(n=Count("id")))
    return render(request, "control/ops/posts.html", {
        "page": _page(request, qs), "status": status, "user": user, "date": day,
        "statuses": [(key, label, counts.get(key, 0)) for key, label in DELIVERY_STATUSES],
        "query": _query_without_page(request),
    })


def _post_flags(post):
    from publishing.views import _modifiable, _retryable

    one = ScheduledPost.objects.filter(pk=post.pk)
    return _retryable(one).exists(), _modifiable(one).exists()


@control_required
def posts_detail(request, pk):
    post = get_object_or_404(ScheduledPost.objects.select_related("account", "owner"), pk=pk)
    can_retry, can_cancel = _post_flags(post)
    return render(request, "control/ops/post_detail.html", {
        "post": post, "can_retry": can_retry, "can_cancel": can_cancel,
        "changes": post.schedule_changes.order_by("-created_at")[:20],
    })


@stepup_required
@require_POST
def posts_retry(request, pk):
    """Owner retry of a FAILED leg: the same guarded reset as publishing.views.retry_failed_post.

    Only legs Meta never accepted (_retryable: no upload id, no external post id) are reset to
    pending with a new claim generation; the scheduler then publishes it once. Nothing is sent here.
    """
    from publishing.views import _next_available_instagram_slot, _retryable

    with transaction.atomic():
        post = _retryable(ScheduledPost.objects.filter(pk=pk)).select_for_update(of=("self",)).first()
        account = post and ConnectedAccount.objects.select_for_update().filter(pk=post.account_id).first()
        reason = ""
        if post is None:
            reason = "not_retryable"
        elif account is None or build_account_sync_state(account, account.user_id)["is_sync_stale"]:
            reason = "account_not_connected"
        if not reason:
            now = timezone.now()
            next_attempt = max(post.scheduled_for, now)
            if post.platform == INSTAGRAM:
                next_attempt = _next_available_instagram_slot(account, next_attempt, exclude_id=post.pk)
            _retryable(ScheduledPost.objects.filter(pk=pk)).update(
                status=POST_STATUS_PENDING, stage="", blocked_reason="", error_message="",
                next_attempt_at=next_attempt, claim_generation=post.claim_generation + 1, lease_expires_at=None,
                attempt_count=0, final_write_started_at=None, ig_container_id="", ig_container_created_at=None,
                updated_at=now,
            )
    audit(request, "ops.post_retry", pk, success=not reason, **({"reason": reason} if reason else {}))
    if reason == "not_retryable":
        messages.error(request, "Only failed posts that Meta never accepted can be retried.")
    elif reason:
        messages.error(request, "The post's account is not connected. The user must reconnect it first.")
    else:
        messages.success(request, "Post queued for retry. The scheduler will publish it shortly.")
    return redirect("control:posts_detail", pk=pk)


@stepup_required
@require_POST
def posts_cancel(request, pk):
    from publishing.views import _modifiable

    with transaction.atomic():
        post = ScheduledPost.objects.select_for_update(of=("self",)).filter(pk=pk).first()
        changed = bool(post) and _modifiable(ScheduledPost.objects.filter(pk=pk)).update(
            status=CANCELLED, stage="cancelled", error_message="", blocked_reason="",
            next_attempt_at=None, lease_expires_at=None, updated_at=timezone.now(),
        )
    audit(request, "ops.post_cancel", pk, success=bool(changed))
    if changed:
        messages.success(request, "Post cancelled.")
    else:
        messages.error(request, "This post has already entered delivery or finished, so it cannot be cancelled.")
    return redirect("control:posts_detail", pk=pk)


# ---- system health ------------------------------------------------------------

def _safe(fn):
    """Run a database-only check in this thread; never raises."""
    try:
        return {"ok": True, "data": fn()}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}


def _probe(fn):
    """Run a Redis/Celery check (no DB access) with a hard time limit; never raises."""
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        return {"ok": True, "data": pool.submit(fn).result(timeout=PROBE_TIMEOUT_SECONDS)}
    except FutureTimeout:
        return {"ok": False, "error": f"No answer within {PROBE_TIMEOUT_SECONDS}s"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
    finally:
        pool.shutdown(wait=False)


def _redis_status(max_keys=20):
    # Own client (the MCP builder's has no socket timeouts, so a dead Redis would hang the probe thread).
    from itertools import islice

    from redis import Redis

    from mcp_servers.redis_celery_server import _redact_redis_url

    client = Redis.from_url(settings.REDIS_URL, decode_responses=True, socket_connect_timeout=2, socket_timeout=2)
    ping = bool(client.ping())
    sizes = {"list": client.llen, "zset": client.zcard, "set": client.scard, "hash": client.hlen,
             "stream": client.xlen, "string": client.strlen}
    keys = []
    for pattern in ("celery*", "unacked*", "*insight*", "*publish*"):
        keys.extend(k for k in islice(client.scan_iter(match=pattern, count=200), max_keys) if k not in keys)
    rows = []
    for key in sorted(keys[:max_keys]):
        kind = client.type(key)
        rows.append({"key": key, "type": kind, "size": sizes[kind](key) if kind in sizes else None})
    return {"redis_url": _redact_redis_url(settings.REDIS_URL), "ping": ping, "dbsize": client.dbsize(), "keys": rows}


def _celery_status():
    # One 1s broadcast ping finds the workers; the follow-up calls stop waiting as soon as all of them reply
    # (limit=), so a healthy Celery answers well inside PROBE_TIMEOUT_SECONDS.
    from social_automation.celery import app as celery_app

    ping = celery_app.control.inspect(timeout=1).ping() or {}
    data = {"worker_count": len(ping), "reachable_workers": sorted(ping),
            "active_task_counts": {}, "reserved_task_counts": {}, "scheduled_task_counts": {}}
    if ping:
        inspector = celery_app.control.inspect(timeout=0.8, destination=list(ping), limit=len(ping))
        for key, call in (("active_task_counts", inspector.active), ("reserved_task_counts", inspector.reserved),
                          ("scheduled_task_counts", inspector.scheduled)):
            data[key] = {worker: len(tasks or []) for worker, tasks in (call() or {}).items()}
    return data


def _pipeline_status():
    from mcp_servers.redis_celery_server import build_publishing_pipeline_status

    return build_publishing_pipeline_status(limit=10)


def _app_version():
    for name in ("APP_VERSION", "GIT_COMMIT", "GIT_SHA"):
        if os.environ.get(name):
            return os.environ[name][:40]
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=settings.BASE_DIR, capture_output=True,
                             text=True, timeout=2, check=False)
        return out.stdout.strip() or "unknown"
    except Exception:  # noqa: BLE001
        return "unknown"


def _db_info():
    from analytics.models import InsightSnapshot

    size = None
    try:
        if connection.vendor == "postgresql":
            with connection.cursor() as cur:
                cur.execute("SELECT pg_database_size(current_database())")
                size = cur.fetchone()[0]
        elif connection.vendor == "sqlite":
            size = Path(connection.settings_dict["NAME"]).stat().st_size
    except Exception:  # noqa: BLE001
        size = None
    return {
        "vendor": connection.vendor,
        "size_mb": round(size / 1024 / 1024, 1) if size else None,
        "counts": [
            ("Users", get_user_model().objects.count()),
            ("Connected accounts", ConnectedAccount.objects.count()),
            ("Scheduled posts", ScheduledPost.objects.count()),
            ("Insight snapshots", InsightSnapshot.objects.count()),
            ("Panel audit entries", AuditLog.objects.count()),
        ],
    }


def _backups():
    """Newest files from deploy/prod/backup.sh, if the backup folder is visible to this process."""
    folder = Path(getattr(settings, "BACKUP_DIR", "") or os.environ.get("BACKUP_DIR", "/var/backups/postzyo"))
    try:
        files = sorted((p for p in folder.iterdir() if p.is_file()), key=lambda p: p.stat().st_mtime, reverse=True)[:6]
    except OSError:
        return {"folder": str(folder), "files": None}
    tz = timezone.get_current_timezone()
    return {"folder": str(folder), "files": [
        {"name": p.name, "size_mb": round(p.stat().st_size / 1024 / 1024, 1),
         "at": datetime.fromtimestamp(p.stat().st_mtime, tz)} for p in files
    ]}


@control_required
def system(request):
    from core.services.meta_client import meta_app_usage_peak

    beat = [
        {"name": name, "task": entry.get("task", ""), "schedule": str(entry.get("schedule", ""))}
        for name, entry in sorted((getattr(settings, "CELERY_BEAT_SCHEDULE", {}) or {}).items())
    ]
    try:
        meta_usage = meta_app_usage_peak()
    except Exception:  # noqa: BLE001 - cache down
        meta_usage = None
    return render(request, "control/ops/system.html", {
        "redis": _probe(_redis_status),
        "celery": _probe(_celery_status),
        "pipeline": _safe(_pipeline_status),
        "beat": beat,
        "meta_usage": meta_usage,
        "ai_provider": get_setting("AI_PROVIDER", ""),
        "ai_model": get_setting("OPENAI_MODEL", ""),
        "version": _app_version(),
        "db": _db_info(),
        "backups": _backups(),
        "checked_at": timezone.now(),
    })


urlpatterns = [
    path("ops/accounts/", connected, name="connected"),
    path("ops/accounts/<int:pk>/resync/", connected_resync, name="connected_resync"),
    path("ops/accounts/<int:pk>/deactivate/", connected_deactivate, name="connected_deactivate"),
    path("ops/posts/", posts, name="posts"),
    path("ops/posts/<int:pk>/", posts_detail, name="posts_detail"),
    path("ops/posts/<int:pk>/retry/", posts_retry, name="posts_retry"),
    path("ops/posts/<int:pk>/cancel/", posts_cancel, name="posts_cancel"),
    path("ops/system/", system, name="system"),
]
