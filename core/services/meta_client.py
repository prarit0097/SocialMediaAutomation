import logging
import os
from datetime import timedelta
import time
from urllib.parse import urlencode

import requests
from django.conf import settings
from django.utils import timezone

from core.constants import META_SCOPES
from core.exceptions import MetaAPIError, MetaPermanentError, MetaPublishOutcomeUnknown, MetaTransientError

logger = logging.getLogger("meta_client")

# 80001-80014: Business Use Case rate limits (pages, IG, ads, etc.).
TRANSIENT_GRAPH_ERROR_CODES = {2, 4, 17, 32, 613, *range(80001, 80015)}
TRANSIENT_GRAPH_ERROR_SUBCODES = {2207003, 2207027, 2207051}
FINAL_WRITE_REJECTION_CODES = {4, 10, 17, 32, 100, 102, 190, 200, 299, 368, 613, 9007, 36003}
FINAL_WRITE_REJECTION_SUBCODES = (2207006, 2207027, 2207042, 2207050)
MAX_PAGING_REQUESTS = 100
# Wording Meta uses when a requested insights metric is invalid/removed for the
# node or API version. Any of these means "skip this metric", not "fail the whole
# fetch" — Meta deprecates page/IG metrics frequently (e.g. page_impressions_unique).
_INVALID_METRIC_MARKERS = (
    "valid insights metric",
    "not available",
    "must be one of the following values",
    "does not support the metric",
    "nonexisting field",
    "no longer supported",
)


def _is_invalid_metric_error(message: str) -> bool:
    msg = (message or "").lower()
    return any(marker in msg for marker in _INVALID_METRIC_MARKERS)


def meta_app_usage_peak() -> float | None:
    """Return the highest recent cached Meta usage percentage across ALL throttle
    dimensions (X-App-Usage, X-Business-Use-Case-Usage, X-Page-Usage), or None.

    Meta can throttle on the per-business or per-page dimension even when the app
    dimension is low, so the shared rate-limit signal must consider all three.
    Populated by MetaClient._check_usage_headers on every Graph response.
    """
    from django.core.cache import cache as _cache

    peaks = []
    for header in ("X-App-Usage", "X-Business-Use-Case-Usage", "X-Page-Usage"):
        value = _cache.get(f"meta_usage:{header}")
        if value is None:
            continue
        try:
            peaks.append(float(value))
        except (TypeError, ValueError):
            continue
    return max(peaks) if peaks else None


def meta_app_over_budget(stop_pct: int | None = None) -> bool:
    """True when cached Meta X-App-Usage is at/above the stop threshold.

    A cache miss (no recent usage signal) is treated as NOT over budget so
    existing behavior is preserved when the cache is empty (e.g. in tests).
    """
    if stop_pct is None:
        stop_pct = int(getattr(settings, "META_APP_USAGE_STOP_PCT", 100) or 100)
    peak = meta_app_usage_peak()
    return peak is not None and peak >= stop_pct

_MIME_TYPES = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
    ".mp4": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm",
    ".m4v": "video/x-m4v", ".avi": "video/x-msvideo",
}


def _mime_type_for_extension(filename: str) -> str:
    ext = os.path.splitext(filename or "")[1].lower()
    return _MIME_TYPES.get(ext, "application/octet-stream")


def _shared_session() -> requests.Session:
    """Return a module-level session with connection pooling.

    Re-uses TCP connections across MetaClient instances instead of
    opening a new connection per API call.  Thread-safe by default.
    """
    global _session
    if _session is None:
        s = requests.Session()
        adapter = requests.adapters.HTTPAdapter(
            pool_connections=20,
            pool_maxsize=50,
            max_retries=0,  # We handle retries ourselves.
        )
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        _session = s
    return _session


_session: requests.Session | None = None
_DEFAULT_REQUESTS_GET = requests.get
_DEFAULT_REQUESTS_POST = requests.post


class MetaClient:
    def __init__(self):
        self.base_url = f"https://graph.facebook.com/{settings.META_GRAPH_VERSION}"
        self._session = _shared_session()

    def _last_7_day_window(self) -> dict:
        until = timezone.now().date()
        since = until - timedelta(days=7)
        return {
            "since": since.isoformat(),
            "until": until.isoformat(),
        }

    def oauth_url(self, state: str, redirect_uri: str | None = None) -> str:
        target_redirect_uri = redirect_uri or settings.META_REDIRECT_URI
        params = urlencode(
            {
                "client_id": settings.META_APP_ID,
                "redirect_uri": target_redirect_uri,
                "state": state,
                "scope": ",".join(META_SCOPES),
                "response_type": "code",
                "auth_type": "rerequest",
            }
        )
        return f"https://www.facebook.com/{settings.META_GRAPH_VERSION}/dialog/oauth?{params}"

    def exchange_code_for_token(self, code: str, redirect_uri: str | None = None) -> dict:
        target_redirect_uri = redirect_uri or settings.META_REDIRECT_URI
        return self._get(
            "/oauth/access_token",
            {
                "client_id": settings.META_APP_ID,
                "client_secret": settings.META_APP_SECRET,
                "redirect_uri": target_redirect_uri,
                "code": code,
            },
        )

    def exchange_user_token_for_long_lived(self, short_lived_token: str) -> dict:
        """Exchange a short-lived user token (~1h) for a long-lived one (~60d).

        Page access tokens derived from a long-lived user token are themselves
        long-lived, which is required for scheduled publishing that runs hours or
        days after connect. Returns the raw response: {access_token, token_type,
        expires_in?}.
        """
        return self._get(
            "/oauth/access_token",
            {
                "grant_type": "fb_exchange_token",
                "client_id": settings.META_APP_ID,
                "client_secret": settings.META_APP_SECRET,
                "fb_exchange_token": short_lived_token,
            },
        )

    def get_managed_pages(self, user_access_token: str) -> list[dict]:
        pages: list[dict] = []
        params = {
            "access_token": user_access_token,
            "fields": "id,name,access_token,picture,instagram_business_account{id,profile_picture_url,username}",
            "limit": 100,
        }
        response = self._get("/me/accounts", params)
        pages.extend(response.get("data", []))

        next_url = (response.get("paging") or {}).get("next")
        while next_url:
            response = self._get_by_url(next_url)
            pages.extend(response.get("data", []))
            next_url = (response.get("paging") or {}).get("next")

        return pages

    def fetch_profile_picture_url(self, platform: str, target_id: str, page_access_token: str) -> str:
        """Fetch a profile/page picture URL. Returns "" on any error (best-effort)."""
        try:
            if str(platform).lower() == "instagram":
                data = self._get(f"/{target_id}", {"access_token": page_access_token, "fields": "profile_picture_url"})
                return str(data.get("profile_picture_url") or "")
            data = self._get(f"/{target_id}", {"access_token": page_access_token, "fields": "picture"})
            return str(((data.get("picture") or {}).get("data") or {}).get("url") or "")
        except MetaAPIError:
            return ""

    def fetch_facebook_published_posts(self, page_id: str, page_access_token: str, limit: int = 50) -> list[dict]:
        # Some pages reject richer field sets depending on role/permissions.
        # Try progressively smaller field sets so we still return FB posts
        # instead of showing a blank table when count endpoint succeeds.
        field_attempts = [
            "id,message,created_time,permalink_url,full_picture,attachments{media_type,media,url,subattachments}",
            "id,message,created_time,permalink_url,full_picture",
            "id,created_time,permalink_url",
        ]
        last_error: MetaAPIError | None = None

        for fields in field_attempts:
            try:
                posts: list[dict] = []
                params = {
                    "access_token": page_access_token,
                    "fields": fields,
                    "limit": min(limit, 100),
                }
                response = self._get(f"/{page_id}/published_posts", params)
                posts.extend(response.get("data", []))

                next_url = (response.get("paging") or {}).get("next")
                while next_url and len(posts) < limit:
                    response = self._get_by_url(next_url)
                    posts.extend(response.get("data", []))
                    next_url = (response.get("paging") or {}).get("next")

                return posts[:limit]
            except MetaAPIError as exc:
                last_error = exc
                continue

        if last_error:
            raise last_error
        return []

    def fetch_facebook_published_posts_count(self, page_id: str, page_access_token: str) -> int | None:
        response = self._get(
            f"/{page_id}/published_posts",
            {
                "access_token": page_access_token,
                "fields": "id",
                "limit": 100,
            },
        )
        count = len(response.get("data", []))
        next_url = (response.get("paging") or {}).get("next")
        pages_seen = 1

        while next_url and pages_seen < MAX_PAGING_REQUESTS:
            response = self._get_by_url(next_url)
            count += len(response.get("data", []))
            next_url = (response.get("paging") or {}).get("next")
            pages_seen += 1

        return count

    def publish_facebook_post(self, page_id: str, page_access_token: str, message: str) -> dict:
        return self._post_publication(
            f"/{page_id}/feed",
            {
                "access_token": page_access_token,
                "message": message,
            },
        )

    def publish_facebook_photo(
        self,
        page_id: str,
        page_access_token: str,
        image_url: str | None = None,
        caption: str | None = None,
        source_bytes: bytes | None = None,
        source_filename: str | None = None,
    ) -> dict:
        payload = {
            "access_token": page_access_token,
            "published": "true",
        }
        if caption:
            # Graph API /{page}/photos uses "message" for the feed story text,
            # NOT "caption".  Using the wrong key causes the post text / hashtags
            # to be silently dropped, destroying reach and engagement.
            payload["message"] = caption

        files = None
        if source_bytes:
            # Direct multipart upload — same as native FB app.  Gives Meta the
            # original file at full quality instead of making their CDN re-fetch
            # from our server (which adds latency and can degrade quality).
            fname = source_filename or "photo.jpg"
            ct = _mime_type_for_extension(fname)
            files = {"source": (fname, source_bytes, ct)}
        elif image_url:
            payload["url"] = image_url

        return self._post_publication(
            f"/{page_id}/photos",
            payload,
            files=files,
            id_fields=("post_id", "id"),
        )

    def publish_facebook_video(
        self,
        page_id: str,
        page_access_token: str,
        video_url: str | None = None,
        description: str | None = None,
        title: str | None = None,
        source_bytes: bytes | None = None,
        source_filename: str | None = None,
    ) -> dict:
        payload = {"access_token": page_access_token}
        if description:
            payload["description"] = description
        if title:
            payload["title"] = title

        files = None
        if source_bytes:
            fname = source_filename or "video.mp4"
            ct = _mime_type_for_extension(fname)
            files = {"source": (fname, source_bytes, ct)}
        elif video_url:
            payload["file_url"] = video_url

        return self._post_publication(
            f"/{page_id}/videos",
            payload,
            timeout=120,
            files=files,
            id_fields=("post_id", "id"),
        )

    def get_facebook_video_publish_status(self, video_id: str, page_access_token: str) -> dict:
        return self._get(f"/{video_id}", {"fields": "status", "access_token": page_access_token})

    def get_facebook_page_post_status(self, post_id: str, page_access_token: str) -> dict:
        return self._get(f"/{post_id}", {"fields": "is_published", "access_token": page_access_token})

    def find_facebook_page_post_for_video(self, page_id: str, video_id: str, page_access_token: str) -> str | None:
        try:
            video = self._get(f"/{video_id}", {"fields": "post_id", "access_token": page_access_token})
        except MetaAPIError:
            video = {}
        direct_id = str(video.get("post_id") or "") if isinstance(video, dict) else ""
        if direct_id.startswith(f"{page_id}_"):
            return direct_id

        payload = self._get(
            f"/{page_id}/published_posts",
            {"fields": "id,object_id", "limit": 25, "access_token": page_access_token},
        )
        rows = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            return None
        for row in rows:
            if isinstance(row, dict) and str(row.get("object_id") or "") == str(video_id) and row.get("id"):
                return str(row["id"])
        return None

    def create_instagram_media(
        self,
        ig_user_id: str,
        page_access_token: str,
        media_url: str,
        caption: str,
        media_kind: str = "image",
        source_bytes: bytes | None = None,
        source_filename: str | None = None,
    ) -> dict:
        payload = {
            "access_token": page_access_token,
            "caption": caption,
        }
        if media_kind == "video":
            # IG Graph now requires REELS for feed video publishing.
            payload["media_type"] = "REELS"

            if source_bytes:
                # Resumable upload: Meta downloads from its own infra instead
                # of fetching from our server — avoids Content-Type / SSL /
                # redirect failures that cause status_code=ERROR.
                try:
                    resumable_payload = {**payload, "upload_type": "resumable"}
                    container = self._post(f"/{ig_user_id}/media", resumable_payload)
                    upload_uri = container.get("uri")
                    if not upload_uri:
                        raise MetaTransientError(
                            f"IG resumable container missing upload URI. Response: {container}"
                        )
                    self._upload_ig_resumable_video(
                        upload_uri, page_access_token, source_bytes, source_filename,
                    )
                    return container
                except (MetaTransientError, MetaPermanentError) as resumable_exc:
                    # Resumable upload failed — fall back to video_url so
                    # the publish still has a chance to succeed.
                    logger.warning(
                        "IG resumable upload failed, falling back to video_url: %s",
                        resumable_exc,
                    )
                    payload["video_url"] = media_url
            else:
                payload["video_url"] = media_url
        else:
            payload["image_url"] = media_url
        return self._post(f"/{ig_user_id}/media", payload)

    def _upload_ig_resumable_video(
        self,
        upload_uri: str,
        access_token: str,
        source_bytes: bytes,
        source_filename: str | None = None,
    ) -> None:
        """Upload raw video bytes to an IG resumable-upload URI."""
        fname = source_filename or "video.mp4"
        content_type = _mime_type_for_extension(fname)
        headers = {
            "Authorization": f"OAuth {access_token}",
            "offset": "0",
            "file_size": str(len(source_bytes)),
            "Content-Type": content_type,
        }
        attempts = self._retry_attempts()
        last_error: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                resp = requests.post(
                    upload_uri,
                    data=source_bytes,
                    headers=headers,
                    timeout=300,
                )
                if resp.status_code >= 400:
                    body = resp.text[:500]
                    raise MetaTransientError(
                        f"IG resumable upload HTTP {resp.status_code}: {body}"
                    )
                return
            except requests.RequestException as exc:
                last_error = exc
                if attempt < attempts:
                    time.sleep(2.0 * attempt)
                    continue
        raise MetaTransientError(
            f"IG resumable upload failed after {attempts} attempts: {type(last_error).__name__}"
        )

    def publish_instagram_media(self, ig_user_id: str, page_access_token: str, creation_id: str) -> dict:
        return self._post_publication(
            f"/{ig_user_id}/media_publish",
            {
                "access_token": page_access_token,
                "creation_id": creation_id,
            },
        )

    def get_instagram_container_status(self, creation_id: str, page_access_token: str) -> dict:
        return self._get(
            f"/{creation_id}",
            {"access_token": page_access_token, "fields": "status,status_code"},
        )

    def check_ig_publishing_limit(
        self, ig_user_id: str, page_access_token: str,
    ) -> dict:
        """Check IG content publishing quota via official endpoint.

        Returns dict with keys: quota_usage, quota_total, quota_remaining.
        Raises MetaTransientError if the endpoint is unreachable.
        """
        payload = self._get(
            f"/{ig_user_id}/content_publishing_limit",
            {"access_token": page_access_token, "fields": "config,quota_usage"},
        )
        row = payload
        if isinstance(payload, dict) and "data" in payload:
            rows = payload["data"]
            row = rows[0] if isinstance(rows, list) and rows else None
        try:
            quota_total = int(row["config"]["quota_total"])
            quota_usage = int(row["quota_usage"])
        except (KeyError, TypeError, ValueError) as exc:
            raise MetaTransientError("Instagram returned no usable publishing quota.") from exc
        if quota_total <= 0 or quota_usage < 0:
            raise MetaTransientError("Instagram returned an invalid publishing quota.")
        return {
            "quota_usage": quota_usage,
            "quota_total": quota_total,
            "quota_remaining": max(0, quota_total - quota_usage),
        }

    def wait_for_instagram_media_ready(
        self,
        creation_id: str,
        page_access_token: str,
        timeout: int | None = None,
        poll_interval: int | None = None,
    ) -> dict:
        timeout = timeout if isinstance(timeout, int) and timeout > 0 else max(120, int(getattr(settings, "META_IG_READY_TIMEOUT", 300)))
        poll_interval = (
            poll_interval
            if isinstance(poll_interval, int) and poll_interval > 0
            else max(5, int(getattr(settings, "META_IG_READY_POLL_INTERVAL", 12)))
        )
        started = time.monotonic()
        latest_payload = {}
        latest_transient_error: MetaTransientError | None = None
        consecutive_rate_limits = 0
        # Brief initial pause to avoid immediate burst polling.
        initial_wait = min(8, poll_interval, timeout // 2)
        time.sleep(initial_wait)
        while time.monotonic() - started < timeout:
            try:
                latest_payload = self.get_instagram_container_status(creation_id, page_access_token)
                latest_transient_error = None
                consecutive_rate_limits = 0
            except MetaTransientError as exc:
                latest_transient_error = exc
                consecutive_rate_limits += 1
                # Progressive backoff on rate limits: the more consecutive
                # failures, the longer we wait.
                rl_backoff = min(60, (poll_interval + 5) * consecutive_rate_limits)
                time.sleep(rl_backoff)
                continue
            status_code = str(latest_payload.get("status_code") or "").upper()
            status = str(latest_payload.get("status") or "").upper()
            if status_code in {"FINISHED", "PUBLISHED"} or status in {"FINISHED", "PUBLISHED"}:
                return latest_payload
            if status_code == "EXPIRED" or status == "EXPIRED":
                logger.warning("ig container expired creation_id=%s payload=%s", creation_id, latest_payload)
                raise MetaTransientError(
                    f"Instagram media container expired during processing. "
                    f"A fresh container will be created on retry. status_code={status_code or 'unknown'}"
                )
            if status_code in {"ERROR", "FAILED"} or status in {"ERROR", "FAILED"}:
                logger.warning(
                    "ig container processing error creation_id=%s status_code=%s status=%s payload=%s",
                    creation_id, status_code, status, latest_payload,
                )
                raise MetaTransientError(
                    f"Instagram media processing returned {status_code or status}. "
                    f"Container will be recreated on retry. status_code={status_code or 'unknown'}"
                )
            time.sleep(poll_interval)

        if latest_transient_error:
            raise MetaTransientError(
                f"Instagram media status checks were rate-limited/transiently failing. Last error: {latest_transient_error}"
            )
        raise MetaTransientError("Instagram media processing did not finish in time. Retry will try again.")

    def fetch_facebook_insights(self, page_id: str, page_access_token: str) -> list[dict]:
        # page_impressions_unique and page_posts_impressions were removed by Meta
        # (page reach/impressions deprecation); requesting them wasted a Graph call
        # and — when Meta returns a hard error instead of empty data — could abort the
        # whole FB fetch. page_follows/page_post_engagements/page_views_total still work.
        metrics = [
            "page_post_engagements",
            "page_actions_post_reactions_like_total",
            "page_views_total",
            "page_follows",
        ]
        insights: list[dict] = []
        params_window = self._last_7_day_window()

        for metric in metrics:
            try:
                data = self._get(
                    f"/{page_id}/insights",
                    {
                        "access_token": page_access_token,
                        "metric": metric,
                        "period": "day",
                        **params_window,
                    },
                )
                insights.extend(data.get("data", []))
            except MetaPermanentError as exc:
                if _is_invalid_metric_error(str(exc)):
                    continue
                raise

        page_data = self._get(
            f"/{page_id}",
            {
                "access_token": page_access_token,
                "fields": "fan_count,followers_count",
            },
        )

        def _append_counter_metric(metric_name: str, field_name: str) -> None:
            if field_name not in page_data:
                return
            if any(metric.get("name") == metric_name for metric in insights):
                return
            insights.append(
                {
                    "name": metric_name,
                    "values": [{"value": page_data.get(field_name)}],
                    "period": "lifetime",
                }
            )

        _append_counter_metric("fan_count", "fan_count")
        _append_counter_metric("followers_count", "followers_count")
        return insights

    def fetch_instagram_insights(self, ig_user_id: str, page_access_token: str) -> list[dict]:
        # Query metrics one-by-one so unsupported metrics do not fail the whole response.
        # profile_views and website_clicks were removed for IG on Graph v21+ and hard-error
        # on v22, which (depending on wording) could abort the fetch. Dropped.
        metrics = [
            "reach",
            "follower_count",
            "accounts_engaged",
            "total_interactions",
            "likes",
            "comments",
            "shares",
            "saves",
            "views",
        ]
        insights: list[dict] = []
        total_value_metrics = {
            "accounts_engaged",
            "total_interactions",
            "likes",
            "comments",
            "shares",
            "saves",
            "views",
        }
        lifetime_metrics = {
            "accounts_engaged",
            "total_interactions",
            "likes",
            "comments",
            "shares",
            "saves",
            "views",
        }
        params_window = self._last_7_day_window()

        for metric in metrics:
            base_params = {
                "access_token": page_access_token,
                "metric": metric,
                **params_window,
            }
            attempt_params = [
                {**base_params, "period": "day"},
            ]
            if metric in total_value_metrics:
                attempt_params.append({**base_params, "period": "day", "metric_type": "total_value"})
                if metric in lifetime_metrics:
                    attempt_params.append({**base_params, "period": "lifetime", "metric_type": "total_value"})
                # Some Graph versions accept total_value metric_type without period.
                attempt_params.append({**base_params, "metric_type": "total_value"})

            last_message = ""
            for params in attempt_params:
                try:
                    data = self._get(f"/{ig_user_id}/insights", params)
                    insights.extend(data.get("data", []))
                    last_message = ""
                    break
                except MetaPermanentError as exc:
                    last_message = str(exc).lower()
                    if _is_invalid_metric_error(last_message) or "metric_type=total_value" in last_message:
                        continue
                    raise
            if last_message:
                continue

        # Always merge profile-level counters because follower_count is often day-delta style.
        profile_data = self._get(
            f"/{ig_user_id}",
            {
                "access_token": page_access_token,
                "fields": "followers_count,follows_count,media_count",
            },
        )

        def _append_counter_metric(metric_name: str, field_name: str) -> None:
            if field_name not in profile_data:
                return
            if any(m.get("name") == metric_name for m in insights):
                return
            insights.append(
                {
                    "name": metric_name,
                    "values": [{"value": profile_data.get(field_name)}],
                    "period": "lifetime",
                }
            )

        _append_counter_metric("followers_count", "followers_count")
        _append_counter_metric("follows_count", "follows_count")
        _append_counter_metric("media_count", "media_count")
        return insights

    def fetch_instagram_published_posts(self, ig_user_id: str, page_access_token: str, limit: int = 50) -> list[dict]:
        media: list[dict] = []
        params = {
            "access_token": page_access_token,
            "fields": "id,caption,media_type,media_product_type,media_url,thumbnail_url,timestamp,permalink,like_count,comments_count",
            "limit": min(limit, 100),
        }
        response = self._get(f"/{ig_user_id}/media", params)
        media.extend(response.get("data", []))

        next_url = (response.get("paging") or {}).get("next")
        while next_url and len(media) < limit:
            response = self._get_by_url(next_url)
            media.extend(response.get("data", []))
            next_url = (response.get("paging") or {}).get("next")

        return media[:limit]

    def fetch_business_discovery(self, ig_user_id: str, page_access_token: str, username: str, media_limit: int = 30) -> dict:
        """Public profile + recent media of another IG Business/Creator account.

        `username` must already be validated (letters, digits, '.' and '_'); it is
        interpolated into the field expansion.
        """
        media_fields = "timestamp,like_count,comments_count,media_type,media_product_type,caption,permalink"
        fields = (
            f"business_discovery.username({username}){{username,name,biography,website,"
            f"followers_count,follows_count,media_count,media.limit({int(media_limit)}){{{media_fields}}}}}"
        )
        data = self._get(f"/{ig_user_id}", {"access_token": page_access_token, "fields": fields})
        return data.get("business_discovery") or {}

    def fetch_instagram_media_stats(self, media_id: str, page_access_token: str) -> dict:
        likes_count = None
        comments_count = None
        views_count = None
        shares_count = None
        saves_count = None
        errors: list[str] = []
        stats_timeout = max(8, int(getattr(settings, "META_POST_STATS_TIMEOUT", 12)))

        try:
            media_data = self._get_with_transient_retry(
                f"/{media_id}",
                {
                    "access_token": page_access_token,
                    "fields": "like_count,comments_count",
                },
                stats_timeout,
            )
            likes_count = media_data.get("like_count")
            comments_count = media_data.get("comments_count")
        except MetaAPIError as exc:
            errors.append(f"media node: {exc}")

        # Instagram media insights metrics vary by media type and API version.
        # Query one-by-one with fallback params to maximize compatibility.
        # Only metrics we store: 'impressions' was removed for IG media in Graph v22,
        # 'reach' was never used, and likes/comments come from the media node above
        # (insights only queried for them when the node lookup returned nothing).
        metrics = ["views", "shares", "saved"]
        if likes_count is None:
            metrics.append("likes")
        if comments_count is None:
            metrics.append("comments")
        total_value_metrics = set(metrics)

        for metric in metrics:
            params_list = [{"access_token": page_access_token, "metric": metric}]
            if metric in total_value_metrics:
                params_list.append({"access_token": page_access_token, "metric": metric, "metric_type": "total_value"})
                params_list.append(
                    {
                        "access_token": page_access_token,
                        "metric": metric,
                        "period": "lifetime",
                        "metric_type": "total_value",
                    }
                )

            metric_value = None
            for params in params_list:
                try:
                    insight_data = self._get_with_transient_retry(f"/{media_id}/insights", params, stats_timeout)
                    items = insight_data.get("data", [])
                    if not items:
                        continue
                    item = items[0]
                    if isinstance(item.get("total_value"), dict):
                        metric_value = item["total_value"].get("value")
                    if metric_value is None:
                        values = item.get("values") or []
                        if values and isinstance(values[0], dict):
                            metric_value = values[0].get("value")
                    if metric_value is not None:
                        break
                except MetaAPIError as exc:
                    message = str(exc).lower()
                    if (
                        "must be one of the following values" in message
                        or "not available for this media type" in message
                        or "metric_type=total_value" in message
                    ):
                        continue
                    errors.append(f"{metric}: {exc}")
                    break

            if metric_value is None:
                continue

            if metric == "views" and views_count is None:
                views_count = metric_value
            elif metric == "likes" and likes_count is None:
                likes_count = metric_value
            elif metric == "comments" and comments_count is None:
                comments_count = metric_value
            elif metric == "shares" and shares_count is None:
                shares_count = metric_value
            elif metric == "saved" and saves_count is None:
                saves_count = metric_value

        stats_error = None
        if likes_count is None and comments_count is None and views_count is None and shares_count is None and saves_count is None and errors:
            stats_error = " | ".join(errors)

        return {
            "total_likes": likes_count,
            "total_comments": comments_count,
            "total_views": views_count,
            "total_shares": shares_count,
            "total_saves": saves_count,
            "stats_error": stats_error,
        }

    def fetch_facebook_post_stats(self, post_id: str, page_access_token: str) -> dict:
        likes_count = None
        comments_count = None
        views_count = None
        shares_count = None
        errors: list[str] = []
        stats_timeout = max(8, int(getattr(settings, "META_POST_STATS_TIMEOUT", 12)))
        target_post_id = str(post_id or "")

        # Facebook video publishing can return a video node id (numeric) while post insights are tied
        # to a post id (pageId_postId). Resolve once so stats lookups hit the right node.
        if "_" not in target_post_id:
            try:
                resolved = self._get_with_transient_retry(
                    f"/{target_post_id}",
                    {
                        "access_token": page_access_token,
                        "fields": "post_id",
                    },
                    stats_timeout,
                )
                resolved_post_id = str(resolved.get("post_id") or "").strip()
                if resolved_post_id:
                    target_post_id = resolved_post_id
            except MetaAPIError:
                # Keep original id if resolution is not available for this node.
                pass

        # Secondary fallback.
        try:
            post_data = self._get_with_transient_retry(
                f"/{target_post_id}",
                {
                    "access_token": page_access_token,
                    "fields": "reactions.summary(total_count).limit(0),comments.summary(total_count).limit(0)",
                },
                stats_timeout,
            )
            if likes_count is None:
                likes_count = (post_data.get("reactions") or {}).get("summary", {}).get("total_count")
            if comments_count is None:
                comments_count = (post_data.get("comments") or {}).get("summary", {}).get("total_count")
        except MetaAPIError as exc:
            errors.append(f"reactions/comments: {exc}")

        # Per-metric fallback to avoid failing on unsupported metric names.
        insight_metrics = [
            "post_impressions_unique",
            "post_reactions_by_type_total",
            "post_reactions_like_total",
            "post_activity_by_action_type",
        ]
        for metric in insight_metrics:
            try:
                insight_data = self._get_with_transient_retry(
                    f"/{target_post_id}/insights",
                    {
                        "access_token": page_access_token,
                        "metric": metric,
                    },
                    stats_timeout,
                )
                insights = insight_data.get("data", [])
                if not insights:
                    continue
                values = insights[0].get("values") or []
                if not values or not isinstance(values[0], dict):
                    continue
                metric_value = values[0].get("value")

                if metric == "post_impressions_unique" and views_count is None:
                    views_count = metric_value
                elif metric == "post_reactions_by_type_total" and likes_count is None and isinstance(metric_value, dict):
                    likes_count = sum(v for v in metric_value.values() if isinstance(v, int))
                elif metric == "post_reactions_like_total" and likes_count is None:
                    likes_count = metric_value
                elif metric == "post_activity_by_action_type" and comments_count is None and isinstance(metric_value, dict):
                    comments_count = metric_value.get("comment")
                    if shares_count is None:
                        shares_count = metric_value.get("share")
            except MetaAPIError as exc:
                errors.append(f"{metric}: {exc}")

        stats_error = None
        if likes_count is None and comments_count is None and views_count is None and shares_count is None:
            stats_error = " | ".join(errors) if errors else "Meta did not return post engagement metrics."
            try:
                token_debug = self.debug_token(page_access_token).get("data", {})
                granted_scopes = set(token_debug.get("scopes") or [])
                required_scopes = {"pages_read_engagement", "read_insights"}
                missing_scopes = sorted(required_scopes - granted_scopes)
                if missing_scopes:
                    stats_error = f"{stats_error} | missing_scopes: {', '.join(missing_scopes)}"
            except MetaAPIError:
                # Keep original stats_error if token debug fails.
                pass

        return {
            "total_likes": likes_count,
            "total_comments": comments_count,
            "total_views": views_count,
            "total_shares": shares_count,
            "total_saves": None,
            "stats_error": stats_error,
        }

    def debug_token(self, input_token: str) -> dict:
        app_access_token = f"{settings.META_APP_ID}|{settings.META_APP_SECRET}"
        return self._get(
            "/debug_token",
            {
                "input_token": input_token,
                "access_token": app_access_token,
            },
        )

    def _retry_attempts(self) -> int:
        try:
            configured = int(getattr(settings, "META_REQUEST_RETRY_ATTEMPTS", 2))
        except (TypeError, ValueError):
            configured = 2
        return 1 if configured < 1 else configured

    def _request_with_retry(self, method: str, url: str, *, timeout: int, params: dict | None = None, data: dict | None = None, files: dict | None = None):
        attempts = self._retry_attempts()
        last_error: Exception | None = None
        session = self._session
        for attempt in range(1, attempts + 1):
            try:
                if method == "GET":
                    get_impl = requests.get if requests.get is not _DEFAULT_REQUESTS_GET else session.get
                    return get_impl(url, params=params, timeout=timeout)
                post_impl = requests.post if requests.post is not _DEFAULT_REQUESTS_POST else session.post
                return post_impl(url, data=data, files=files, timeout=timeout)
            except requests.RequestException as exc:
                last_error = exc
                if attempt < attempts:
                    time.sleep(1.0 + attempt * 0.5)
                    continue
                raise MetaTransientError(
                    # Never embed exc text: it carries the request URL incl. access_token/client_secret.
                    f"Meta API network error after {attempts} attempts: {type(exc).__name__}"
                ) from exc

        # Safety fallback; execution should have already raised above.
        raise MetaTransientError(f"Meta API network error: {type(last_error).__name__}")

    def _transient_retry_attempts(self) -> int:
        try:
            configured = int(getattr(settings, "META_POST_STATS_RETRIES", 2))
        except (TypeError, ValueError):
            configured = 2
        return 1 if configured < 1 else configured

    def _get_with_transient_retry(self, path: str, params: dict, timeout: int) -> dict:
        attempts = self._transient_retry_attempts()
        for attempt in range(1, attempts + 1):
            try:
                return self._get(path, params, timeout=timeout)
            except MetaTransientError:
                if attempt < attempts:
                    time.sleep(1.0 + attempt * 0.5)
                    continue
                raise
        # Safety fallback; execution should have already returned or raised above.
        raise MetaTransientError("Meta transient retry exhausted")

    def _get(self, path: str, params: dict, timeout: int = 20) -> dict:
        response = self._request_with_retry(
            "GET",
            f"{self.base_url}{path}",
            params=params,
            timeout=timeout,
        )
        return self._handle_response(response)

    def _get_by_url(self, url: str, timeout: int = 20) -> dict:
        response = self._request_with_retry("GET", url, timeout=timeout)
        return self._handle_response(response)

    def _post(self, path: str, data: dict, timeout: int = 60, files: dict | None = None) -> dict:
        response = self._request_with_retry(
            "POST",
            f"{self.base_url}{path}",
            data=data,
            timeout=timeout,
            files=files,
        )
        return self._handle_response(response)

    def _post_publication(
        self, path: str, data: dict, *, timeout: int = 60,
        files: dict | None = None, id_fields: tuple[str, ...] = ("id",),
    ) -> dict:
        # A retry or a followed redirect can repeat an already-applied Graph mutation.
        post = requests.post if requests.post is not _DEFAULT_REQUESTS_POST else self._session.post
        try:
            response = post(
                f"{self.base_url}{path}", data=data, files=files, timeout=timeout, allow_redirects=False,
            )
        except requests.RequestException as exc:
            raise MetaPublishOutcomeUnknown("Connection lost during Meta publish. Verify the outcome before retrying.") from exc

        return self._handle_response(response, publication_id_fields=id_fields)

    # ------------------------------------------------------------------ #
    # X-App-Usage / X-Page-Usage proactive throttle
    # ------------------------------------------------------------------ #
    # Meta returns these headers on every Graph API response.  When any
    # metric exceeds ~80 % we inject a short sleep so the next call doesn't
    # push us into a rate-limit error.  At >90 % we sleep longer.  This is
    # per Meta's best-practice guidance (see Executive Summary §5).
    _APP_USAGE_THROTTLE_PCT = 75   # start slowing down
    _APP_USAGE_HARD_PCT = 90       # aggressive backoff

    def _check_usage_headers(self, response: requests.Response) -> None:
        """Read X-App-Usage / X-Page-Usage and cache (non-blocking).

        Publishing tasks check the cached usage and self-throttle if needed.
        Web requests are NOT blocked — they just update the usage cache.
        """
        import json as _json
        from django.core.cache import cache as _cache

        # Percentage keys Meta reports in usage headers. estimated_time_to_regain_access
        # is in MINUTES (not a percentage) and must NOT be treated as a usage %.
        _PCT_KEYS = ("call_count", "total_cputime", "total_time")
        ttl = int(getattr(settings, "META_USAGE_CACHE_TTL", 300) or 300)
        regain_minutes = 0.0
        for header in ("X-App-Usage", "X-Business-Use-Case-Usage", "X-Page-Usage"):
            raw = response.headers.get(header)
            if not raw:
                continue
            try:
                usage = _json.loads(raw)
            except (ValueError, TypeError):
                continue
            # X-App-Usage / X-Page-Usage are flat {"call_count":N, "total_cputime":N, "total_time":N}.
            # X-Business-Use-Case-Usage is keyed by business-id -> list of per-type dicts that also
            # carry estimated_time_to_regain_access (minutes); parse percentages by key name only.
            pcts: list[float] = []
            if isinstance(usage, dict):
                for v in usage.values():
                    if isinstance(v, (int, float)):
                        pcts.append(float(v))
                    elif isinstance(v, list):
                        for item in v:
                            if not isinstance(item, dict):
                                continue
                            for key in _PCT_KEYS:
                                val = item.get(key)
                                if isinstance(val, (int, float)):
                                    pcts.append(float(val))
                            regain = item.get("estimated_time_to_regain_access")
                            if isinstance(regain, (int, float)):
                                regain_minutes = max(regain_minutes, float(regain))
            if not pcts:
                continue
            peak = max(pcts)
            # Just cache the peak usage; publishing tasks will check it
            # and throttle themselves. Don't block the web request.
            _cache.set(f"meta_usage:{header}", peak, timeout=ttl)
            if peak >= self._APP_USAGE_HARD_PCT:
                logger.warning("Meta %s at %.0f%% (cached for publishing throttle)", header, peak)
            elif peak >= self._APP_USAGE_THROTTLE_PCT:
                logger.info("Meta %s at %.0f%% (cached for publishing throttle)", header, peak)
        # Persist Meta's authoritative cooldown (minutes) so retry logic can honor it.
        if regain_minutes > 0:
            _cache.set("meta_buc_regain_minutes", regain_minutes, timeout=ttl)

    def _handle_response(
        self, response: requests.Response, *, publication_id_fields: tuple[str, ...] = (),
    ) -> dict:
        # Track X-App-Usage to proactively throttle when approaching limits.
        self._check_usage_headers(response)

        try:
            payload = response.json()
        except ValueError as exc:
            if publication_id_fields:
                raise MetaPublishOutcomeUnknown(
                    "Meta returned an unreadable publish response. Verify the outcome before retrying.",
                    status_code=response.status_code,
                ) from exc
            if response.status_code < 400:
                raise MetaTransientError(
                    f"Meta returned HTTP {response.status_code} with non-JSON body",
                    status_code=response.status_code,
                ) from exc
            payload = {"raw": response.text}

        error = payload.get("error") if isinstance(payload, dict) else None
        if publication_id_fields:
            success = 200 <= response.status_code < 300 and not error and isinstance(payload, dict)
            if success and any(
                isinstance(payload.get(field), str) and payload[field].strip()
                for field in publication_id_fields
            ):
                return payload
            definitive_error = (
                400 <= response.status_code < 500 and response.status_code != 408
                and isinstance(error, dict) and type(error.get("code")) is int
                and (error["code"] in FINAL_WRITE_REJECTION_CODES
                     or error.get("error_subcode") in FINAL_WRITE_REJECTION_SUBCODES)
            )
            if not definitive_error:
                raise MetaPublishOutcomeUnknown(
                    "Meta did not confirm or definitively reject the publication. Verify the outcome before retrying.",
                    status_code=response.status_code,
                )
        elif response.status_code < 400:
            return payload

        error = error if isinstance(error, dict) else {}
        message = error.get("message", "Meta API request failed")
        code = error.get("code")
        subcode = error.get("error_subcode")
        user_msg = error.get("error_user_msg")
        user_title = error.get("error_user_title")
        details = []
        if code is not None:
            details.append(f"code={code}")
        if subcode is not None:
            details.append(f"subcode={subcode}")
        if user_title:
            details.append(f"title={user_title}")
        if user_msg:
            details.append(f"user_msg={user_msg}")
        if details:
            message = f"{message} ({', '.join(details)})"
        lower_msg = (message or "").lower()
        lower_user_msg = (user_msg or "").lower()

        # --- IG-specific permanent errors that should NOT be retried ---
        # Code 9 + subcode 2207042: 24-hour publishing limit exceeded.
        if code == 9 and subcode == 2207042:
            raise MetaPermanentError(
                f"Instagram 24-hour publishing limit reached for this account. "
                f"Remaining posts will be queued for tomorrow. ({message})",
                status_code=response.status_code, payload=payload,
            )
        # Code 368: duplicate/repeated content flagged as spam.
        if code == 368:
            raise MetaPermanentError(
                f"Instagram rejected this post as duplicate or repeated content. "
                f"Change the caption/hashtags and try again. ({message})",
                status_code=response.status_code, payload=payload,
            )
        # Code 25 + subcode 2207050 is noisy in practice: Meta can return it
        # transiently during Instagram publishing even when the account is
        # otherwise healthy and posting manually. Treat it as retryable so one
        # bad response does not strand the post in failed state.
        if code == 25 and subcode == 2207050:
            raise MetaTransientError(
                f"Instagram temporarily rejected publishing access for this account. "
                f"Auto-retry will try again. If this repeats, verify the account in the Instagram app. ({message})",
                status_code=response.status_code, payload=payload,
            )
        # Code 24 + subcode 2207006: container expired / media not found.
        if code == 24 and subcode == 2207006:
            raise MetaTransientError(
                f"Instagram media container expired or not found. "
                f"A fresh container will be created on retry. ({message})",
                status_code=response.status_code, payload=payload,
            )
        # Code 36003: invalid aspect ratio.
        if code == 36003:
            raise MetaPermanentError(
                f"Instagram rejected the media due to invalid aspect ratio. "
                f"Supported: 1:1, 4:5, 1.91:1 (images) or 9:16 (Reels). ({message})",
                status_code=response.status_code, payload=payload,
            )
        # "Media posted before" — duplicate detection, not retryable.
        if "media posted before" in lower_msg or "media has already been posted" in lower_msg:
            raise MetaPermanentError(
                f"Instagram flagged this as duplicate content. Change the media or caption. ({message})",
                status_code=response.status_code, payload=payload,
            )
        # Code 9 (general) without specific subcode: often transient server-side.
        if code == 9 and subcode not in {2207042, 2207050}:
            raise MetaTransientError(
                f"Instagram returned a server error. Auto-retry will attempt again. ({message})",
                status_code=response.status_code, payload=payload,
            )

        # --- General transient errors (retryable) ---
        if (
            code == -2
            or code in TRANSIENT_GRAPH_ERROR_CODES
            or error.get("is_transient") is True
            or subcode in TRANSIENT_GRAPH_ERROR_SUBCODES
            or "timeout" in (user_title or "").lower()
            or code == 9007
            or "media is not ready" in lower_user_msg
            or "media is not ready" in lower_msg
            or "try again later" in lower_msg
            or "rate limit" in lower_msg
            or "too many requests" in lower_msg
            or "temporarily unavailable" in lower_msg
            or "unknown error" in lower_msg
            or "an unknown error" in lower_msg
            or "request timed out" in lower_msg
            or "service temporarily" in lower_msg
            or "could not fetch" in lower_msg
            or "failed to fetch" in lower_msg
            or "connection reset" in lower_msg
            or "server error" in lower_msg
        ):
            raise MetaTransientError(message, status_code=response.status_code, payload=payload)
        if response.status_code >= 500 or response.status_code == 429:
            raise MetaTransientError(message, status_code=response.status_code, payload=payload)

        raise MetaPermanentError(message, status_code=response.status_code, payload=payload)
