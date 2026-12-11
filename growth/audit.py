"""Free public Instagram audit: fetch a Business/Creator profile via Meta Business Discovery and score it."""

import logging
import re
from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.utils import timezone

from core.constants import INSTAGRAM
from core.exceptions import MetaAPIError, MetaTransientError
from core.services.meta_client import MetaClient, meta_app_over_budget
from integrations.models import ConnectedAccount

from .models import PublicAudit

logger = logging.getLogger("growth.audit")

HANDLE_RE = re.compile(r"^[a-z0-9._]{1,30}$")
HASHTAG_RE = re.compile(r"#\w+")
AUDIT_FRESH_FOR = timedelta(hours=6)
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
SLOTS = [(6, 9), (9, 12), (12, 15), (15, 18), (18, 21), (21, 24), (0, 6)]


class AuditError(Exception):
    """Message is safe to show the visitor."""


def normalize_handle(raw: str) -> str | None:
    handle = str(raw or "").strip().lstrip("@").strip().lower()
    # Accept a pasted profile link too: instagram.com/<handle>/
    match = re.search(r"instagram\.com/([^/?#]+)", handle)
    if match:
        handle = match.group(1)
    return handle if HANDLE_RE.match(handle) else None


def _host_account() -> ConnectedAccount | None:
    """The owner's own connected IG account makes the Business Discovery calls."""
    return (
        ConnectedAccount.objects.filter(platform=INSTAGRAM, is_active=True, user__email__in=settings.CONTROL_OWNER_EMAILS)
        .order_by("-updated_at")
        .first()
    )


def _slot_label(hour: int) -> str:
    for start, end in SLOTS:
        if start <= hour < end:
            def fmt(h):
                h = h % 24
                return f"{(h % 12) or 12} {'AM' if h < 12 else 'PM'}"
            return f"{fmt(start)} - {fmt(end)}"
    return ""


def score_profile(profile: dict, now: datetime | None = None) -> dict:
    """Pure scoring of a Business Discovery payload. Returns the report dict."""
    now = now or timezone.now()
    tz = ZoneInfo(settings.TIME_ZONE)
    followers = int(profile.get("followers_count") or 0)
    raw_media = ((profile.get("media") or {}).get("data")) or []

    posts = []
    for row in raw_media:
        try:
            ts = datetime.fromisoformat(str(row.get("timestamp")).replace("+0000", "+00:00"))
        except (TypeError, ValueError):
            continue
        likes = row.get("like_count")
        comments = int(row.get("comments_count") or 0)
        caption = str(row.get("caption") or "")
        posts.append(
            {
                "ts": ts,
                "likes": likes if isinstance(likes, int) else None,
                "comments": comments,
                "engagement": (likes if isinstance(likes, int) else 0) + comments,
                "format": "REELS" if row.get("media_product_type") == "REELS" else str(row.get("media_type") or "IMAGE"),
                "caption": caption,
                "permalink": str(row.get("permalink") or ""),
            }
        )
    posts.sort(key=lambda p: p["ts"], reverse=True)
    n = len(posts)

    # Engagement (40)
    avg_eng = sum(p["engagement"] for p in posts) / n if n else 0
    er = (avg_eng / followers * 100) if followers else 0.0
    s_eng = min(1.0, er / 5) * 40

    # Consistency (25): posts per week across the sampled window, target 4/week.
    if n:
        span_days = max(7.0, (now - posts[-1]["ts"]).total_seconds() / 86400)
        per_week = n / (span_days / 7)
        days_since_last = (now - posts[0]["ts"]).days
    else:
        per_week, days_since_last = 0.0, None
    s_cons = min(1.0, per_week / 4) * 25
    if days_since_last is not None and days_since_last > 30:
        s_cons /= 2

    # Content mix (15): number of distinct formats (image, video/reels, carousel).
    formats = defaultdict(int)
    for p in posts:
        key = "Reels / video" if p["format"] in {"REELS", "VIDEO"} else ("Carousel" if p["format"] == "CAROUSEL_ALBUM" else "Image")
        formats[key] += 1
    s_mix = {0: 0, 1: 5, 2: 10}.get(len(formats), 15)

    # Captions & hashtags (10)
    avg_caption = sum(len(p["caption"]) for p in posts) / n if n else 0
    avg_tags = sum(len(HASHTAG_RE.findall(p["caption"])) for p in posts) / n if n else 0
    s_cap = (5 if avg_caption >= 50 else round(avg_caption / 10)) + (5 if 3 <= avg_tags <= 15 else (2 if avg_tags else 0))

    # Profile completeness (10)
    s_prof = (5 if str(profile.get("biography") or "").strip() else 0) + (5 if str(profile.get("website") or "").strip() else 0)

    score = round(s_eng + s_cons + s_mix + s_cap + s_prof)
    grade = "Excellent" if score >= 80 else "Good" if score >= 60 else "Average" if score >= 40 else "Needs work"

    # Best times: average engagement per weekday and per 3-hour slot (IST).
    by_day, by_slot = defaultdict(list), defaultdict(list)
    for p in posts:
        local = p["ts"].astimezone(tz)
        by_day[local.weekday()].append(p["engagement"])
        by_slot[_slot_label(local.hour)].append(p["engagement"])
    best_days = [WEEKDAYS[d] for d, _ in sorted(by_day.items(), key=lambda kv: -sum(kv[1]) / len(kv[1]))[:2]]
    best_slots = [s for s, _ in sorted(by_slot.items(), key=lambda kv: -sum(kv[1]) / len(kv[1]))[:2]]
    enough_for_times = n >= 6

    tips = []
    if er < 1:
        tips.append("Engagement is low for your audience size. Ask a clear question or add a save-worthy tip in every caption.")
    if per_week < 3:
        tips.append(f"You post about {per_week:.1f} times a week. Aim for 4 posts a week; consistency is the fastest growth lever.")
    if days_since_last is not None and days_since_last > 14:
        tips.append(f"Your last post was {days_since_last} days ago. Restart with a simple reel this week.")
    if "Reels / video" not in formats:
        tips.append("No Reels in your recent posts. Reels get the widest reach on Instagram; add at least 2 a week.")
    if "Carousel" not in formats:
        tips.append("Try carousels for tips and how-tos; they earn saves and shares.")
    if avg_tags < 3:
        tips.append("Use 3 to 10 relevant hashtags per post so new people can discover you.")
    if avg_caption < 50:
        tips.append("Write longer captions with a hook in the first line and a call to action at the end.")
    if not str(profile.get("website") or "").strip():
        tips.append("Add a link in your bio. A free Postzyo link-in-bio page can hold all your links.")
    if enough_for_times and best_days:
        tips.append(f"Your posts do best on {' and '.join(best_days)}, around {best_slots[0]} IST. Schedule your key posts then.")

    top = sorted(posts, key=lambda p: p["engagement"], reverse=True)[:3]
    return {
        "username": str(profile.get("username") or ""),
        "name": str(profile.get("name") or ""),
        "biography": str(profile.get("biography") or "")[:300],
        "website": str(profile.get("website") or ""),
        "followers": followers,
        "following": int(profile.get("follows_count") or 0),
        "media_count": int(profile.get("media_count") or 0),
        "sampled_posts": n,
        "score": score,
        "grade": grade,
        "breakdown": [
            {"label": "Engagement", "points": round(s_eng), "max": 40},
            {"label": "Posting consistency", "points": round(s_cons), "max": 25},
            {"label": "Content mix", "points": s_mix, "max": 15},
            {"label": "Captions and hashtags", "points": s_cap, "max": 10},
            {"label": "Profile completeness", "points": s_prof, "max": 10},
        ],
        "engagement_rate": round(er, 2),
        "avg_likes": round(sum(p["likes"] or 0 for p in posts) / n) if n else 0,
        "avg_comments": round(sum(p["comments"] for p in posts) / n, 1) if n else 0,
        "posts_per_week": round(per_week, 1),
        "days_since_last_post": days_since_last,
        "formats": dict(formats),
        "avg_hashtags": round(avg_tags, 1),
        "best_days": best_days if enough_for_times else [],
        "best_slots": best_slots if enough_for_times else [],
        "top_posts": [
            {"caption": p["caption"][:120], "permalink": p["permalink"], "likes": p["likes"], "comments": p["comments"]}
            for p in top
        ],
        "tips": tips[:6],
        "audited_at": now.isoformat(),
    }


def run_audit(handle: str) -> tuple[PublicAudit, bool]:
    """Return (audit, fresh_lookup). Reuses an audit younger than AUDIT_FRESH_FOR."""
    existing = PublicAudit.objects.filter(handle=handle).first()
    if existing and existing.updated_at > timezone.now() - AUDIT_FRESH_FOR:
        return existing, False

    host = _host_account()
    if not host or meta_app_over_budget(80):
        raise AuditError("The free audit is busy right now. Please try again in a little while.")

    try:
        profile = MetaClient().fetch_business_discovery(host.ig_user_id or host.page_id, host.access_token, handle)
    except MetaTransientError as exc:
        logger.warning("audit transient error handle=%s error=%s", handle, exc)
        raise AuditError("Instagram is busy right now. Please try again in a few minutes.") from exc
    except MetaAPIError as exc:
        logger.info("audit lookup failed handle=%s error=%s", handle, exc)
        raise AuditError(
            "We couldn't find a public Instagram Business or Creator account with that handle. "
            "Personal accounts can't be audited; switch to a professional account in Instagram settings."
        ) from exc
    if not profile:
        raise AuditError("We couldn't read that profile. Check the handle and try again.")

    audit, _ = PublicAudit.objects.update_or_create(handle=handle, defaults={"data": score_profile(profile)})
    return audit, True
