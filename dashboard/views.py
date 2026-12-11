import json
import hashlib
import hmac
import logging
import os
import re
import unicodedata
import uuid
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlparse

import requests
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from accounts.models import UserProfile
from accounts.subscriptions import SUBSCRIPTION_PLAN_CONFIG
from analytics.ai_service import PLAN_LANGUAGES
from core.exceptions import MetaAPIError
from core.services.meta_client import MetaClient
from core.throttle import throttle_per_user
from dashboard.models import SubscriptionOrder
from integrations.models import ConnectedAccount
from integrations.sync_state import SYNC_FRESHNESS_WINDOW, get_recent_sync_time


def _normalize_base_url(value: str) -> str:
    return (value or "").strip().rstrip("/")


ENV_META_KEYS = ("META_APP_ID", "META_APP_SECRET", "META_REDIRECT_URI")
ENV_SIMPLE_VALUE_RE = re.compile(r"^[A-Za-z0-9_./:@+-]+$")
SUBSCRIPTION_ORDER_CACHE_TTL = 3600
RAZORPAY_NOT_CONFIGURED_MESSAGE = "Razorpay is not configured. Please contact support."
RAZORPAY_WEBHOOK_EVENTS = {"payment.captured", "order.paid"}
RAZORPAY_REVOKE_EVENTS = {"refund.processed", "payment.dispute.lost"}

logger = logging.getLogger("dashboard")


def _razorpay_capture_verified(
    order_id: str, payment_id: str, billing_cycle: str, expected_amount: int | None = None
) -> tuple[bool, str | None]:
    """Defense-in-depth payment capture check. No-op unless RAZORPAY_VERIFY_CAPTURE=True.

    When enabled, fetches the payment from Razorpay and requires it to be CAPTURED for
    the right order/amount/currency. Fails OPEN on a Razorpay API hiccup (the HMAC has
    already proven authenticity) so a transient outage never blocks a genuine payment;
    fails CLOSED only on a definitive mismatch (e.g. not captured, wrong amount).
    """
    if not getattr(settings, "RAZORPAY_VERIFY_CAPTURE", False):
        return True, None
    plan = SUBSCRIPTION_PLAN_CONFIG.get(billing_cycle)
    if not plan:
        return True, None
    key_id = str(getattr(settings, "RAZORPAY_KEY_ID", "") or "").strip()
    key_secret = str(getattr(settings, "RAZORPAY_KEY_SECRET", "") or "").strip()
    expected_currency = str(getattr(settings, "RAZORPAY_CURRENCY", "INR") or "INR").strip().upper()
    try:
        resp = requests.get(
            f"https://api.razorpay.com/v1/payments/{payment_id}",
            auth=(key_id, key_secret),
            timeout=20,
        )
    except requests.RequestException as exc:
        logger.warning("razorpay capture fetch failed (fail-open) order=%s error=%s", order_id, exc)
        return True, None
    if resp.status_code >= 400:
        logger.warning("razorpay capture fetch http %s (fail-open) order=%s", resp.status_code, order_id)
        return True, None
    try:
        data = resp.json()
    except ValueError:
        return True, None
    if str(data.get("order_id") or "") != order_id:
        return False, "Payment does not match this order."
    # Require a CAPTURED payment. An 'authorized' payment can still be voided and never
    # settle, so accepting it would activate a paid plan for money that may never arrive
    # — defeating the whole point of the capture check. The order is NOT consumed on
    # rejection, so a brief authorize->capture lag is recoverable by re-verifying.
    status = str(data.get("status") or "").lower()
    if status != "captured":
        return False, "Payment capture is still pending. Please retry in a moment."
    # Compare with what this order was created for, so a later price change can't reject it.
    if int(data.get("amount") or 0) != int(expected_amount or plan["amount_paise"]):
        return False, "Payment amount does not match the selected plan."
    if str(data.get("currency") or "").upper() != expected_currency:
        return False, "Payment currency does not match."
    return True, None


def _env_file_path() -> Path:
    return Path(getattr(settings, "BASE_DIR", Path.cwd())) / ".env"


def _mask_secret(secret: str) -> str:
    token = str(secret or "").strip()
    if not token:
        return ""
    if len(token) <= 4:
        return "*" * len(token)
    return f"{'*' * (len(token) - 4)}{token[-4:]}"


def _meta_config_payload() -> dict:
    app_id = str(getattr(settings, "META_APP_ID", "") or "").strip()
    app_secret = str(getattr(settings, "META_APP_SECRET", "") or "").strip()
    redirect_uri = str(getattr(settings, "META_REDIRECT_URI", "") or "").strip()

    return {
        "meta_app_id": app_id,
        "meta_redirect_uri": redirect_uri,
        "meta_app_secret_masked": _mask_secret(app_secret),
        "meta_app_secret_configured": bool(app_secret),
    }


def _env_serialize_value(value: str) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        return ""
    if ENV_SIMPLE_VALUE_RE.fullmatch(normalized):
        return normalized
    escaped = normalized.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _upsert_env_values(file_path: Path, updates: dict[str, str]) -> None:
    lines = file_path.read_text(encoding="utf-8").splitlines(keepends=True) if file_path.exists() else []
    updated_lines: list[str] = []
    seen_keys: set[str] = set()

    for line in lines:
        replaced = False
        for key, value in updates.items():
            if re.match(rf"^\s*{re.escape(key)}\s*=", line):
                updated_lines.append(f"{key}={_env_serialize_value(value)}\n")
                seen_keys.add(key)
                replaced = True
                break
        if not replaced:
            updated_lines.append(line if line.endswith("\n") else f"{line}\n")

    for key, value in updates.items():
        if key in seen_keys:
            continue
        if updated_lines and updated_lines[-1].strip():
            updated_lines.append("\n")
        updated_lines.append(f"{key}={_env_serialize_value(value)}\n")

    file_path.write_text("".join(updated_lines), encoding="utf-8")


def _apply_meta_runtime_settings(updates: dict[str, str]) -> None:
    for key in ENV_META_KEYS:
        value = str(updates.get(key) or "").strip()
        setattr(settings, key, value)
        os.environ[key] = value


def _validate_meta_config(app_id: str, app_secret: str, redirect_uri: str) -> list[str]:
    errors: list[str] = []
    if not app_id:
        errors.append("META_APP_ID is required.")
    if not app_secret:
        errors.append("META_APP_SECRET is required.")
    if not redirect_uri:
        errors.append("META_REDIRECT_URI is required.")

    for key, value in {
        "META_APP_ID": app_id,
        "META_APP_SECRET": app_secret,
        "META_REDIRECT_URI": redirect_uri,
    }.items():
        # Rejects newlines, tabs and other control/format chars that could inject extra .env lines.
        if any((ch.isspace() and ch != " ") or unicodedata.category(ch).startswith("C") for ch in value):
            errors.append(f"{key} cannot contain newline or control characters.")

    if redirect_uri:
        parts = urlparse(redirect_uri)
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            errors.append("META_REDIRECT_URI must be a valid absolute http/https URL.")
        public_host = urlparse(_normalize_base_url(getattr(settings, "PUBLIC_BASE_URL", ""))).netloc
        if public_host and parts.netloc and parts.netloc != public_host:
            errors.append(f"META_REDIRECT_URI must use the PUBLIC_BASE_URL host ({public_host}).")
    return errors


def _profile_payload(user) -> dict:
    from publishing.models import WAITING_STATES, ScheduledPost

    profile, _ = UserProfile.objects.get_or_create(user=user)
    profile.refresh_subscription_state()

    accounts = ConnectedAccount.objects.filter(user=user, is_active=True)
    total_accounts = accounts.count()
    fb_accounts = accounts.filter(platform="facebook").count()
    ig_accounts = accounts.filter(platform="instagram").count()

    post_qs = ScheduledPost.objects.filter(owner=user, account__user=user)
    total_published = post_qs.filter(status="published").count()
    total_failed = post_qs.filter(status="failed").count()
    total_pending = post_qs.filter(status__in=WAITING_STATES).count()
    total_scheduled = post_qs.count()

    today = timezone.localdate()
    expiry = profile.subscription_expires_on
    plan, status, expiry_label = profile.subscription_plan, profile.subscription_status, None
    from control.access import LIFETIME, full_access_end
    from control.security import is_owner_email

    # Full access (owner / complimentary grant) overrides what is shown; stored profile values stay untouched.
    access_end = full_access_end(user)
    if access_end is not None:
        plan = "Lifetime (owner)" if is_owner_email(user.email) else "Complimentary"
        status = UserProfile.SUBSCRIPTION_STATUS_ACTIVE
        expiry = None if access_end == LIFETIME else access_end
        expiry_label = "Lifetime" if access_end == LIFETIME else None
    days_left = (expiry - today).days if expiry and expiry >= today else (None if expiry_label else 0)

    return {
        "email": user.email,
        "first_name": profile.resolved_first_name,
        "last_name": profile.resolved_last_name,
        "profile_picture_url": profile.profile_picture_url,
        "full_access": access_end is not None,
        "subscription_plan": plan,
        "subscription_status": status,
        "subscription_expires_on": expiry.isoformat() if expiry else None,
        "subscription_expires_label": expiry_label or (expiry.isoformat() if expiry else None),
        "days_left": days_left,
        "member_since": user.date_joined.strftime("%b %d, %Y") if user.date_joined else None,
        "connected_accounts": total_accounts,
        "fb_accounts": fb_accounts,
        "ig_accounts": ig_accounts,
        "stats": {
            "total_scheduled": total_scheduled,
            "published": total_published,
            "failed": total_failed,
            "pending": total_pending,
        },
    }


def _subscription_page_payload(user) -> dict:
    profile, _ = UserProfile.objects.get_or_create(user=user)
    profile.refresh_subscription_state()
    normalized_plan = (profile.subscription_plan or "").strip().lower()
    normalized_status = (profile.subscription_status or "").strip().lower()
    is_active = normalized_status == "active"
    from control.access import LIFETIME, full_access_end

    access_end = full_access_end(user)
    return {
        "full_access": access_end is not None,
        "full_access_lifetime": access_end == LIFETIME,
        "full_access_until": access_end if access_end not in (None, LIFETIME) else None,
        "razorpay_key_id": str(getattr(settings, "RAZORPAY_KEY_ID", "") or "").strip(),
        "currency": str(getattr(settings, "RAZORPAY_CURRENCY", "INR") or "INR").strip().upper(),
        "plans": SUBSCRIPTION_PLAN_CONFIG,
        "current_plan": profile.subscription_plan,
        "current_status": profile.subscription_status,
        "current_expiry": profile.subscription_expires_on.isoformat() if profile.subscription_expires_on else None,
        "is_locked": access_end is None and profile.subscription_status != UserProfile.SUBSCRIPTION_STATUS_ACTIVE,
        "is_monthly_active": is_active and normalized_plan == "monthly",
        "is_yearly_active": is_active and normalized_plan == "yearly",
        "feature_groups": [
            {
                "title": "Operations Core",
                "items": [
                    "Connected account control (FB + IG)",
                    "Reliable local-time post scheduling",
                    "Queue monitoring with retry support",
                ],
            },
            {
                "title": "Performance & Insights",
                "items": [
                    "Cross-platform insights snapshots",
                    "Published post performance table",
                    "Daily heavy auto-refresh automation",
                ],
            },
            {
                "title": "AI + Planning",
                "items": [
                    "AI profile insights and action plans",
                    "Monthly planning board with drag/drop",
                    "Growth-focused workflow for teams",
                ],
            },
        ],
}


def _subscription_order_cache_key(order_id: str) -> str:
    return f"subscription_order:{order_id}"


def _subscription_order_defaults(plan: dict, user) -> dict:
    return {
        "user": user,
        "plan_key": plan["plan_key"],
        "billing_cycle": plan["billing_cycle"],
        "price_label": plan["price_label"],
        "title": plan["title"],
        "amount_paise": int(plan["amount_paise"]),
        "currency": _razorpay_currency(),
    }


def _razorpay_currency() -> str:
    return str(getattr(settings, "RAZORPAY_CURRENCY", "INR") or "INR").strip().upper()


def _clear_meta_runtime_caches(user_id: int | None) -> None:
    if not user_id:
        return
    cache.delete_many(
        [
            f"meta_pages_catalog:{user_id}",
            f"accounts_list_v1:{user_id}",
            f"meta_last_sync:{user_id}",
            f"{TOKEN_HEALTH_CACHE_KEY_PREFIX}:{user_id}",
        ]
    )


def _is_razorpay_configured() -> bool:
    key_id = str(getattr(settings, "RAZORPAY_KEY_ID", "") or "").strip()
    key_secret = str(getattr(settings, "RAZORPAY_KEY_SECRET", "") or "").strip()
    return bool(key_id and key_secret)


def _public_url_status_payload(request):
    public_base_url = _normalize_base_url(settings.PUBLIC_BASE_URL)
    meta_redirect_uri = _normalize_base_url(settings.META_REDIRECT_URI)
    request_base_url = _normalize_base_url(request.build_absolute_uri("/"))

    warnings = []
    notes = []

    public_parts = urlparse(public_base_url) if public_base_url else None
    redirect_parts = urlparse(meta_redirect_uri) if meta_redirect_uri else None
    request_parts = urlparse(request_base_url) if request_base_url else None

    if not public_base_url:
        warnings.append("PUBLIC_BASE_URL is empty. Meta media fetches need a public HTTPS base URL.")
    elif public_parts and public_parts.scheme != "https":
        warnings.append("PUBLIC_BASE_URL must use HTTPS for Meta media fetches.")

    if meta_redirect_uri and redirect_parts and redirect_parts.scheme != "https":
        warnings.append("META_REDIRECT_URI should use HTTPS when testing through a public tunnel/domain.")

    if public_parts and redirect_parts and public_parts.netloc and redirect_parts.netloc:
        if public_parts.netloc != redirect_parts.netloc:
            warnings.append(
                "PUBLIC_BASE_URL and META_REDIRECT_URI point to different hosts. Update them together after tunnel/domain changes."
            )

    if public_parts and request_parts and public_parts.netloc and request_parts.netloc:
        if public_parts.netloc != request_parts.netloc:
            warnings.append(
                f"You are browsing via {request_parts.netloc}, but PUBLIC_BASE_URL points to {public_parts.netloc}."
            )

    if public_parts and public_parts.netloc.endswith("ngrok-free.app"):
        notes.append("Ngrok free domains can rotate or go offline. Update .env after each ngrok restart.")

    return {
        "ok": not warnings,
        "warnings": warnings,
        "notes": notes,
        "public_base_url": public_base_url,
        "meta_redirect_uri": meta_redirect_uri,
        "request_base_url": request_base_url,
    }


TOKEN_HEALTH_CACHE_KEY_PREFIX = "meta_token_health_summary_v1"
TOKEN_HEALTH_CACHE_TTL = 900  # 15 minutes — token state changes rarely
_DEBUG_TOKEN_CACHE_PREFIX = "debug_token_result"
_DEBUG_TOKEN_CACHE_TTL = 600  # 10 minutes per unique token


def _account_label(account: ConnectedAccount) -> str:
    return f"{account.page_name} ({account.platform})"


def _sync_scoped_accounts(user) -> tuple[list[ConnectedAccount], str]:
    recent_sync_time = get_recent_sync_time(getattr(user, "id", None))
    if recent_sync_time:
        window_start = recent_sync_time - SYNC_FRESHNESS_WINDOW
        scoped = list(
            ConnectedAccount.objects.filter(is_active=True, user=user, updated_at__gte=window_start).order_by("id")
        )
        if scoped:
            return scoped, "recent_sync"
    return list(ConnectedAccount.objects.filter(is_active=True, user=user).order_by("id")), "all_connected"


def _stale_connected_accounts(accounts: list[ConnectedAccount], user) -> list[ConnectedAccount]:
    recent_sync_time = get_recent_sync_time(getattr(user, "id", None))
    if not recent_sync_time:
        return []
    window_start = recent_sync_time - SYNC_FRESHNESS_WINDOW
    return [account for account in accounts if account.updated_at < window_start]


def _token_health_payload(user):
    cache_key = f"{TOKEN_HEALTH_CACHE_KEY_PREFIX}:{getattr(user, 'id', 'anon')}"
    cached = cache.get(cache_key)
    if cached:
        return {**cached, "cached": True}

    accounts, scope = _sync_scoped_accounts(user)
    if not accounts:
        payload = {
            "ok": False,
            "level": "bad",
            "label": "Connect required",
            "summary": "No connected Meta accounts found.",
            "reason": "Connect Facebook and Instagram first. Health stays red until at least one account is connected.",
            "next_steps": ["Open Accounts and click Connect Facebook + Instagram to start token monitoring."],
            "checked_accounts": 0,
            "checked_tokens": 0,
            "scope": scope,
            "invalid_accounts": [],
            "validation_error": None,
        }
        cache.set(cache_key, payload, TOKEN_HEALTH_CACHE_TTL)
        return {**payload, "cached": False}

    token_groups: dict[str, list[ConnectedAccount]] = {}
    for account in accounts:
        token_groups.setdefault(account.access_token, []).append(account)

    client = MetaClient()
    invalid_accounts: list[dict] = []
    validation_error = None
    is_rate_limited = False
    for token, grouped_accounts in token_groups.items():
        # Cache debug_token results per unique token to avoid repeated
        # live Meta API calls on every health check refresh.
        # Full sha256 (not truncated) so distinct tokens can never collide on the cache key.
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        dt_cache_key = f"{_DEBUG_TOKEN_CACHE_PREFIX}:{token_hash}"
        cached_data = cache.get(dt_cache_key)
        if cached_data is not None:
            data = cached_data
        else:
            try:
                data = client.debug_token(token).get("data", {})
                cache.set(dt_cache_key, data, _DEBUG_TOKEN_CACHE_TTL)
            except MetaAPIError as exc:
                # Raw Meta/network errors can echo request details; log them, show a generic line.
                logger.warning("token health validation failed user_id=%s error=%s", getattr(user, "id", None), exc)
                is_rate_limited = "code=4" in str(exc).lower()
                validation_error = "Meta token validation could not be completed right now."
                break

        if data.get("is_valid"):
            continue

        invalid_reason = str(data.get("error", {}).get("message") or "Meta marked this access token as invalid.")
        for account in grouped_accounts:
            invalid_accounts.append(
                {
                    "account_id": account.id,
                    "page_name": account.page_name,
                    "platform": account.platform,
                    "reason": invalid_reason,
                }
            )

    if invalid_accounts:
        summary = "One or more Meta tokens are invalid or expired."
        reason = invalid_accounts[0]["reason"]
        payload = {
            "ok": False,
            "level": "bad",
            "label": "Needs reconnect",
            "summary": summary,
            "reason": reason,
            "next_steps": [
                "Open Accounts and click Connect Facebook + Instagram.",
                "Complete Meta reconnect so fresh page tokens are stored.",
                "Click Refresh List after reconnect.",
                "Retry failed posts or run insights refresh again.",
            ],
            "checked_accounts": len(accounts),
            "checked_tokens": len(token_groups),
            "scope": scope,
            "invalid_accounts": invalid_accounts[:6],
            "stale_accounts": [],
            "validation_error": validation_error,
        }
    elif is_rate_limited:
        payload = {
            "ok": True,
            "level": "ok",
            "label": "Healthy",
            "summary": "Recent reconnect completed. Meta health check hit app rate limit before any invalid token was confirmed.",
            "reason": "Meta app request limit reached during validation.",
            "next_steps": [
                "Wait 1-2 minutes and refresh once if you want a fresh validation pass.",
                "If publishing still fails, reconnect the affected profile from Accounts.",
            ],
            "checked_accounts": len(accounts),
            "checked_tokens": len(token_groups),
            "scope": scope,
            "invalid_accounts": [],
            "stale_accounts": [],
            "validation_error": validation_error,
        }
    elif not validation_error:
        payload = {
            "ok": True,
            "level": "ok",
            "label": "Healthy",
            "summary": "Your Meta tokens are connected and currently valid.",
            "reason": (
                f"Validated {len(token_groups)} unique token(s) across {len(accounts)} connected account(s). "
                "Publishing, refresh, and insights calls can continue using the stored tokens."
            ),
            "next_steps": [
                "No action needed right now.",
                "If publishing fails later, reconnect the profile from Accounts and refresh the list.",
            ],
            "checked_accounts": len(accounts),
            "checked_tokens": len(token_groups),
            "scope": scope,
            "invalid_accounts": [],
            "stale_accounts": [],
            "validation_error": None,
        }
    else:
        payload = {
            "ok": True,
            "level": "ok",
            "label": "Connected",
            "summary": "Connected Meta accounts are available in the app.",
            "reason": (
                "Accounts are connected and usable in the workspace. "
                "Meta health validation could not be completed right now."
            ),
            "next_steps": [
                "If scheduling or insights fail later, reconnect from Accounts and refresh the list.",
            ],
            "checked_accounts": len(accounts),
            "checked_tokens": len(token_groups),
            "scope": scope,
            "invalid_accounts": [],
            "stale_accounts": [],
            "validation_error": validation_error,
        }

    cache.set(cache_key, payload, TOKEN_HEALTH_CACHE_TTL)
    return {**payload, "cached": False}


def _can_manage_runtime_meta_config(user) -> bool:
    return bool(getattr(user, "is_authenticated", False) and getattr(user, "is_superuser", False))


@login_required
def home(request):
    return render(request, "dashboard/home.html")


@login_required
def accounts_page(request):
    return render(request, "dashboard/accounts.html")


@login_required
def scheduler_page(request):
    return render(request, "dashboard/scheduler.html")


@login_required
def overview_page(request):
    return render(request, "dashboard/overview.html")


@login_required
def insights_page(request):
    return render(request, "dashboard/insights.html")


@login_required
def ai_insights_page(request):
    return render(request, "dashboard/ai_insights.html")


@login_required
def planning_page(request):
    return render(request, "dashboard/planning.html", {"plan_languages": PLAN_LANGUAGES})


@login_required
def profile_page(request):
    return render(request, "dashboard/profile.html")


@login_required
def subscription_page(request):
    return render(request, "dashboard/subscription.html", {"subscription": _subscription_page_payload(request.user)})


@login_required
def subscription_expired_page(request):
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    profile.refresh_subscription_state()
    return render(
        request,
        "dashboard/subscription_expired.html",
        {
            "subscription_plan": profile.subscription_plan,
            "subscription_status": profile.subscription_status,
            "subscription_expires_on": profile.subscription_expires_on.isoformat() if profile.subscription_expires_on else None,
        },
    )


@login_required
def public_url_status(request):
    return JsonResponse(_public_url_status_payload(request))


@login_required
def token_health_status(request):
    payload = _token_health_payload(request.user)
    note = _resync_partial_note(request.user)
    if note:
        # Keep Health in step with the Accounts page warning about the last token refresh.
        payload = {**payload, "resync_note": note, "next_steps": [note, *payload.get("next_steps", [])]}
    return JsonResponse(payload)


def _resync_partial_note(user) -> str | None:
    from integrations.models import MetaUserToken
    from integrations.sync_state import resync_cache_key

    generation = MetaUserToken.objects.filter(user=user).values_list("generation", flat=True).first()
    resync = (cache.get(resync_cache_key(user.id, generation)) or {}) if generation else {}
    if resync.get("status") != "partial":
        return None
    return resync_partial_message(resync)


def resync_partial_message(resync: dict) -> str:
    failed = int(resync.get("errors") or 0) + int(resync.get("unresolved") or 0)
    count = f"{failed} profile(s)" if failed else "Some profiles"
    return (
        f"{count} did not get a fresh token in the last refresh. Their existing tokens stay in use; "
        "if one of them stops publishing, reconnect it from Accounts."
    )


@login_required
@require_http_methods(["GET", "POST"])
def meta_app_config(request):
    if not _can_manage_runtime_meta_config(request.user):
        return JsonResponse({"error": "Forbidden."}, status=403)

    if request.method == "GET":
        return JsonResponse(_meta_config_payload())

    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON body."}, status=400)

    meta_app_id = str(payload.get("meta_app_id") or "").strip()
    meta_redirect_uri = str(payload.get("meta_redirect_uri") or "").strip()
    submitted_secret = str(payload.get("meta_app_secret") or "").strip()
    current_secret = str(getattr(settings, "META_APP_SECRET", "") or "").strip()
    final_secret = submitted_secret or current_secret

    errors = _validate_meta_config(meta_app_id, final_secret, meta_redirect_uri)
    if errors:
        return JsonResponse({"error": "Validation failed.", "details": " ".join(errors)}, status=400)

    updates = {
        "META_APP_ID": meta_app_id,
        "META_APP_SECRET": final_secret,
        "META_REDIRECT_URI": meta_redirect_uri,
    }

    try:
        _upsert_env_values(_env_file_path(), updates)
    except OSError as exc:
        return JsonResponse({"error": "Unable to update .env", "details": str(exc)}, status=500)

    # Only this worker process picks up the new values now; other gunicorn/celery
    # processes keep the old ones until they restart and re-read .env.
    _apply_meta_runtime_settings(updates)
    _clear_meta_runtime_caches(getattr(request.user, "id", None))

    response = _meta_config_payload()
    response["ok"] = True
    response["message"] = "Meta app configuration saved successfully."
    if "/auth/meta/callback" not in meta_redirect_uri:
        response["warning"] = "META_REDIRECT_URI usually ends with /auth/meta/callback."
    return JsonResponse(response)


@login_required
@require_http_methods(["GET", "POST"])
def profile_data(request):
    if request.method == "GET":
        return JsonResponse(_profile_payload(request.user))

    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON body."}, status=400)

    # Treat an absent key as "no change" and reject an explicitly-empty value, so a
    # partial or empty submit can't silently blank the user's stored name.
    has_first = "first_name" in payload
    has_last = "last_name" in payload
    first_name = str(payload.get("first_name") or "").strip()
    last_name = str(payload.get("last_name") or "").strip()

    errors = []
    if has_first and not first_name:
        errors.append("First name cannot be empty.")
    if has_last and not last_name:
        errors.append("Last name cannot be empty.")
    if has_first and len(first_name) > 150:
        errors.append("First name should be 150 characters or less.")
    if has_last and len(last_name) > 150:
        errors.append("Last name should be 150 characters or less.")

    if errors:
        return JsonResponse({"error": "Validation failed.", "details": " ".join(errors)}, status=400)

    user = request.user
    user_fields = []
    if has_first:
        user.first_name = first_name
        user_fields.append("first_name")
    if has_last:
        user.last_name = last_name
        user_fields.append("last_name")
    if user_fields:
        user.save(update_fields=user_fields)

    profile, _ = UserProfile.objects.get_or_create(user=user)
    profile_fields = []
    if has_first:
        profile.first_name = first_name
        profile_fields.append("first_name")
    if has_last:
        profile.last_name = last_name
        profile_fields.append("last_name")
    if profile_fields:
        profile_fields.append("updated_at")
        profile.save(update_fields=profile_fields)

    response = _profile_payload(user)
    response["ok"] = True
    response["message"] = "Profile updated successfully."
    return JsonResponse(response)


@login_required
@require_http_methods(["POST"])
@throttle_per_user("10/m", scope="subscription_create_order")
def subscription_create_order(request):
    if not _is_razorpay_configured():
        logger.error("razorpay not configured: RAZORPAY_KEY_ID/RAZORPAY_KEY_SECRET missing")
        return JsonResponse({"error": RAZORPAY_NOT_CONFIGURED_MESSAGE}, status=400)

    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON body."}, status=400)

    plan_key = str(payload.get("plan") or "").strip().lower()
    if plan_key not in SUBSCRIPTION_PLAN_CONFIG:
        return JsonResponse({"error": "Invalid plan selected."}, status=400)

    plan = SUBSCRIPTION_PLAN_CONFIG[plan_key]
    currency = str(getattr(settings, "RAZORPAY_CURRENCY", "INR") or "INR").strip().upper()
    key_id = str(getattr(settings, "RAZORPAY_KEY_ID", "") or "").strip()
    key_secret = str(getattr(settings, "RAZORPAY_KEY_SECRET", "") or "").strip()

    order_payload = {
        "amount": int(plan["amount_paise"]),
        "currency": currency,
        "receipt": f"subs_{plan_key}_{uuid.uuid4().hex[:16]}",
        "notes": {
            "plan_key": plan_key,
            "billing_cycle": plan["billing_cycle"],
            "user_id": str(request.user.id),
        },
    }

    try:
        response = requests.post(
            "https://api.razorpay.com/v1/orders",
            auth=(key_id, key_secret),
            json=order_payload,
            timeout=20,
        )
    except requests.RequestException as exc:
        logger.warning("razorpay order create unreachable user_id=%s error=%s", request.user.id, exc)
        return JsonResponse({"error": "Payment service is unreachable right now. Please try again shortly."}, status=502)

    if response.status_code >= 400:
        logger.warning(
            "razorpay order create failed user_id=%s http=%s body=%s",
            request.user.id,
            response.status_code,
            response.text[:300],
        )
        return JsonResponse({"error": "Razorpay order creation failed. Please try again."}, status=502)

    order = response.json()
    order_id = str(order.get("id") or "").strip()
    if order_id:
        SubscriptionOrder.objects.update_or_create(
            order_id=order_id,
            defaults=_subscription_order_defaults(plan, request.user),
        )
        cache.set(
            _subscription_order_cache_key(order_id),
            {
                "user_id": request.user.id,
                "plan_key": plan_key,
                "billing_cycle": plan["billing_cycle"],
                "price_label": plan["price_label"],
                "title": plan["title"],
            },
            SUBSCRIPTION_ORDER_CACHE_TTL,
        )
    return JsonResponse(
        {
            "ok": True,
            "order_id": order_id,
            "amount": order.get("amount"),
            "currency": order.get("currency"),
            "plan": plan_key,
            "razorpay_key_id": key_id,
            "plan_title": plan["title"],
            "price_label": plan["price_label"],
            "prefill": {
                "name": f"{request.user.first_name} {request.user.last_name}".strip() or request.user.username,
                "email": request.user.email,
            },
        }
    )


@login_required
@require_http_methods(["POST"])
@throttle_per_user("20/m", scope="subscription_verify_payment")
def subscription_verify_payment(request):
    if not _is_razorpay_configured():
        logger.error("razorpay not configured: RAZORPAY_KEY_ID/RAZORPAY_KEY_SECRET missing")
        return JsonResponse({"error": RAZORPAY_NOT_CONFIGURED_MESSAGE}, status=400)

    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON body."}, status=400)

    order_id = str(payload.get("razorpay_order_id") or "").strip()
    payment_id = str(payload.get("razorpay_payment_id") or "").strip()
    signature = str(payload.get("razorpay_signature") or "").strip()

    if not order_id or not payment_id or not signature:
        return JsonResponse({"error": "Missing Razorpay verification fields."}, status=400)

    key_secret = str(getattr(settings, "RAZORPAY_KEY_SECRET", "") or "").strip()
    signed_payload = f"{order_id}|{payment_id}".encode("utf-8")
    expected_signature = hmac.new(key_secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()

    if not hmac.compare_digest(expected_signature, signature):
        return JsonResponse({"error": "Payment signature verification failed."}, status=400)

    # Defense-in-depth (RAZORPAY_VERIFY_CAPTURE, on by default): confirm the payment is actually
    # CAPTURED for the right order/amount/currency, closing the authorized-but-not-
    # captured gap. Fails open if the Razorpay API itself is unreachable.
    # Runs BEFORE taking the row lock so a slow Razorpay call never holds it; consumed_at
    # is re-checked under the lock below.
    existing = SubscriptionOrder.objects.filter(order_id=order_id, user=request.user).first()
    precheck_amount = existing.amount_paise if existing else None
    if existing:
        precheck_cycle = "" if existing.consumed_at else str(existing.billing_cycle or "").strip().lower()
    else:
        cached_order = cache.get(_subscription_order_cache_key(order_id)) or {}
        owned = int(cached_order.get("user_id") or 0) == int(request.user.id)
        precheck_cycle = str(cached_order.get("billing_cycle") or "").strip().lower() if owned else ""
    if precheck_cycle in SUBSCRIPTION_PLAN_CONFIG:
        capture_ok, capture_error = _razorpay_capture_verified(order_id, payment_id, precheck_cycle, precheck_amount)
        if not capture_ok:
            return JsonResponse({"error": capture_error or "Payment is not captured yet."}, status=400)

    with transaction.atomic():
        order = (
            SubscriptionOrder.objects.select_for_update()
            .filter(order_id=order_id, user=request.user)
            .first()
        )
        if not order:
            cached_order = cache.get(_subscription_order_cache_key(order_id)) or {}
            if int(cached_order.get("user_id") or 0) != int(request.user.id):
                return JsonResponse({"error": "Payment verification context expired. Please start checkout again."}, status=400)

            billing_cycle = str(cached_order.get("billing_cycle") or "").strip().lower()
            if billing_cycle not in SUBSCRIPTION_PLAN_CONFIG:
                return JsonResponse({"error": "Payment verification context is incomplete. Please retry checkout."}, status=400)

            # get_or_create: two concurrent verifies for the same order must not race to IntegrityError.
            order, _ = SubscriptionOrder.objects.get_or_create(
                order_id=order_id,
                defaults={
                    "user": request.user,
                    "plan_key": str(cached_order.get("plan_key") or billing_cycle),
                    "billing_cycle": billing_cycle,
                    "price_label": str(cached_order.get("price_label") or ""),
                    "title": str(cached_order.get("title") or ""),
                },
            )
            if order.user_id != request.user.id:
                return JsonResponse({"error": "Payment verification context expired. Please start checkout again."}, status=400)
            order = SubscriptionOrder.objects.select_for_update().get(pk=order.pk)

        if order.consumed_at:
            already_processed = bool(order.razorpay_payment_id and order.razorpay_payment_id == payment_id)
            return JsonResponse(
                {
                    "ok": already_processed,
                    "already_processed": already_processed,
                    "message": "Payment was already verified for this order.",
                    "payment_id": order.razorpay_payment_id or payment_id,
                    "order_id": order_id,
                    "subscription": _profile_payload(request.user),
                },
                status=200 if already_processed else 409,
            )

        billing_cycle = str(order.billing_cycle or "").strip().lower()
        if billing_cycle not in SUBSCRIPTION_PLAN_CONFIG:
            return JsonResponse({"error": "Payment verification context is incomplete. Please retry checkout."}, status=400)

        try:
            profile = _fulfil_order(order, payment_id)
        except ValueError:
            return JsonResponse({"error": "Unsupported billing cycle returned by payment verification."}, status=400)

    cache.delete(_subscription_order_cache_key(order_id))
    # Invalidate middleware subscription cache so the user gets access immediately.
    cache.delete(f"sub_profile:{request.user.pk}")

    return JsonResponse(
        {
            "ok": True,
            "message": (
                f"Payment verified successfully. Your {profile.subscription_plan} plan is active until "
                f"{profile.subscription_expires_on.isoformat()}."
            ),
            "payment_id": payment_id,
            "order_id": order_id,
            "subscription": _profile_payload(request.user),
        }
    )


def _fulfil_order(order: SubscriptionOrder, payment_id: str) -> UserProfile:
    """Activate the order's plan and mark it consumed. Caller must hold the order row lock.

    Raises ValueError for an unsupported billing cycle (nothing is saved in that case).
    """
    profile, _ = UserProfile.objects.select_for_update().get_or_create(user_id=order.user_id)
    profile.activate_paid_plan(str(order.billing_cycle or "").strip().lower())
    order.razorpay_payment_id = payment_id
    order.status = SubscriptionOrder.STATUS_VERIFIED
    order.consumed_at = timezone.now()
    order.save(update_fields=["razorpay_payment_id", "status", "consumed_at", "updated_at"])
    return profile


@csrf_exempt
@require_http_methods(["POST"])
def razorpay_webhook(request):
    """Server-to-server Razorpay webhook: activates a paid order even if the browser
    never called verify-payment. Opt-in: disabled (404) unless RAZORPAY_WEBHOOK_SECRET is set.
    After a valid signature it always answers 2xx so Razorpay does not retry forever.
    """
    secret = str(getattr(settings, "RAZORPAY_WEBHOOK_SECRET", "") or "").strip()
    if not secret:
        return HttpResponse(status=404)

    signature = str(request.headers.get("X-Razorpay-Signature") or "").strip()
    expected = hmac.new(secret.encode("utf-8"), request.body, hashlib.sha256).hexdigest()
    if not signature or not hmac.compare_digest(expected, signature):
        logger.warning("razorpay webhook rejected: bad signature")
        return JsonResponse({"error": "Invalid signature."}, status=400)

    try:
        event = json.loads(request.body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        logger.warning("razorpay webhook ignored: invalid JSON body")
        return JsonResponse({"ok": True, "ignored": True})

    event_type = str(event.get("event") or "")
    if event_type in RAZORPAY_REVOKE_EVENTS:
        return _razorpay_webhook_revoke(event_type, event.get("payload") or {})
    if event_type not in RAZORPAY_WEBHOOK_EVENTS:
        return JsonResponse({"ok": True, "ignored": True})

    payload = event.get("payload") or {}
    payment = (payload.get("payment") or {}).get("entity") or {}
    order_entity = (payload.get("order") or {}).get("entity") or {}
    order_id = str(payment.get("order_id") or order_entity.get("id") or "").strip()
    payment_id = str(payment.get("id") or "").strip()
    amount = payment.get("amount") if payment else order_entity.get("amount_paid")
    currency = str(payment.get("currency") or order_entity.get("currency") or "").strip().upper()
    if not order_id or not payment_id:
        logger.warning("razorpay webhook ignored: missing ids event=%s", event_type)
        return JsonResponse({"ok": True, "ignored": True})

    with transaction.atomic():
        order = SubscriptionOrder.objects.select_for_update().filter(order_id=order_id).first()
        if not order or order.consumed_at:
            return JsonResponse({"ok": True, "already_processed": bool(order)})

        plan = SUBSCRIPTION_PLAN_CONFIG.get(str(order.billing_cycle or "").strip().lower())
        if not plan:
            logger.warning("razorpay webhook: unknown billing cycle order=%s", order_id)
            return JsonResponse({"ok": True, "ignored": True})
        expected_amount = int(order.amount_paise or plan["amount_paise"])
        expected_currency = (order.currency or _razorpay_currency()).upper()
        try:
            amount_matches = int(amount or 0) == expected_amount
        except (TypeError, ValueError):
            amount_matches = False
        if not amount_matches or currency != expected_currency:
            logger.warning(
                "razorpay webhook amount mismatch order=%s amount=%s %s expected=%s %s",
                order_id, amount, currency, expected_amount, expected_currency,
            )
            return JsonResponse({"ok": True, "ignored": True})

        try:
            _fulfil_order(order, payment_id)
        except ValueError:
            logger.warning("razorpay webhook: unsupported billing cycle order=%s", order_id)
            return JsonResponse({"ok": True, "ignored": True})

    cache.delete(_subscription_order_cache_key(order_id))
    cache.delete(f"sub_profile:{order.user_id}")
    logger.info("razorpay webhook activated order=%s user_id=%s", order_id, order.user_id)
    return JsonResponse({"ok": True})


def _razorpay_webhook_revoke(event_type: str, payload: dict):
    """Full refund or lost dispute: take the order's plan duration back off the subscription.

    Only the part of the order's term that is still in the future is taken back
    (term counted from when the order was consumed), so refunding an old, already
    used-up order never cuts into a newer purchase. New expiry is floored at yesterday.
    Idempotent via refunded_at. Partial refunds are ignored.
    """
    payment = (payload.get("payment") or {}).get("entity") or {}
    refund = (payload.get("refund") or {}).get("entity") or {}
    order_id = str(payment.get("order_id") or "").strip()
    payment_id = str(payment.get("id") or refund.get("payment_id") or "").strip()
    if not order_id:
        logger.warning("razorpay webhook %s ignored: no order id", event_type)
        return JsonResponse({"ok": True, "ignored": True})

    with transaction.atomic():
        order = (
            SubscriptionOrder.objects.select_for_update()
            .filter(order_id=order_id, consumed_at__isnull=False)
            .first()
        )
        if not order or order.refunded_at:
            return JsonResponse({"ok": True, "ignored": True})
        if order.razorpay_payment_id and payment_id and order.razorpay_payment_id != payment_id:
            logger.warning("razorpay webhook %s ignored: payment mismatch order=%s", event_type, order_id)
            return JsonResponse({"ok": True, "ignored": True})
        plan = SUBSCRIPTION_PLAN_CONFIG.get(str(order.billing_cycle or "").strip().lower())
        if not plan:
            logger.warning("razorpay webhook %s: unknown billing cycle order=%s", event_type, order_id)
            return JsonResponse({"ok": True, "ignored": True})

        if event_type == "refund.processed":
            order_amount = int(order.amount_paise or plan["amount_paise"])
            try:
                paid = int(payment.get("amount") or 0)
                fully_refunded = (paid > 0 and int(payment.get("amount_refunded") or 0) >= paid) or int(
                    refund.get("amount") or 0
                ) >= order_amount
            except (TypeError, ValueError):
                fully_refunded = False
            if not fully_refunded:
                logger.info("razorpay webhook partial refund ignored order=%s", order_id)
                return JsonResponse({"ok": True, "ignored": True})

        profile, _ = UserProfile.objects.select_for_update().get_or_create(user_id=order.user_id)
        today = timezone.localdate()
        yesterday = today - timedelta(days=1)
        current = profile.subscription_expires_on or yesterday
        bought_on = timezone.localdate(order.consumed_at)
        if plan["billing_cycle"] == "yearly":
            term_end = UserProfile._add_years(bought_on, 1)
        else:
            term_end = UserProfile._add_months(bought_on, 1)
        unused_days = (term_end - today).days
        if unused_days > 0:
            profile.subscription_expires_on = max(current - timedelta(days=unused_days), yesterday)
            profile.save(update_fields=["subscription_expires_on", "updated_at"])
            profile.refresh_subscription_state()

        order.refunded_at = timezone.now()
        order.save(update_fields=["refunded_at", "updated_at"])

    cache.delete(f"sub_profile:{order.user_id}")
    logger.info("razorpay webhook %s revoked order=%s user_id=%s", event_type, order_id, order.user_id)
    return JsonResponse({"ok": True})
