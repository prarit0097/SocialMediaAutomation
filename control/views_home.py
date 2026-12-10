"""Control panel dashboard: headline numbers, 30-day trend, recent panel activity."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db.models import Count, Q, Sum
from django.db.models.functions import TruncDate
from django.shortcuts import render
from django.urls import NoReverseMatch, path, reverse
from django.utils import timezone

from .models import AccessGrant, AuditLog
from .security import control_required

CHART_DAYS = 30


def _paid_orders():
    from dashboard.models import SubscriptionOrder

    return SubscriptionOrder.objects.filter(status=SubscriptionOrder.STATUS_VERIFIED, refunded_at__isnull=True)


def _kpis(now, today):
    from integrations.models import ConnectedAccount
    from publishing.models import ScheduledPost

    from core.constants import POST_STATUS_FAILED

    users = get_user_model().objects.all()
    profiles = users.filter(profile__isnull=False)
    trial = Q(profile__subscription_plan__iexact="trial") | Q(profile__subscription_plan__iexact="starter")
    month_start = now.astimezone(timezone.get_current_timezone()).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    healthy = Q(is_active=True) & (Q(token_expires_at__isnull=True) | Q(token_expires_at__gt=now))
    accounts = ConnectedAccount.objects.aggregate(
        healthy=Count("id", filter=healthy), broken=Count("id", filter=~healthy),
    )
    revenue_paise = _paid_orders().filter(created_at__gte=month_start).aggregate(v=Sum("amount_paise"))["v"] or 0
    return {
        "users_total": users.count(),
        "users_week": users.filter(date_joined__gte=now - timedelta(days=7)).count(),
        "paid_active": profiles.filter(profile__subscription_expires_on__gte=today).exclude(trial).count(),
        "trials": profiles.filter(trial, profile__subscription_expires_on__gte=today).count(),
        "expired": profiles.filter(profile__subscription_expires_on__lt=today).count(),
        "grants": AccessGrant.objects.filter(revoked_at__isnull=True)
        .filter(Q(expires_on__isnull=True) | Q(expires_on__gte=today)).count(),
        "revenue_month": revenue_paise / 100,
        "posts_today": ScheduledPost.objects.filter(scheduled_for__date=today).count(),
        "failed_24h": ScheduledPost.objects.filter(status=POST_STATUS_FAILED, updated_at__gte=now - timedelta(hours=24)).count(),
        "accounts_healthy": accounts["healthy"],
        "accounts_broken": accounts["broken"],
    }


def _daily(qs, field, value=None):
    rows = qs.order_by().annotate(day=TruncDate(field)).values("day").annotate(v=Sum(value) if value else Count("id"))
    return {row["day"]: row["v"] or 0 for row in rows}


def _chart(now, today):
    start = today - timedelta(days=CHART_DAYS - 1)
    since = now - timedelta(days=CHART_DAYS + 1)
    signups = _daily(get_user_model().objects.filter(date_joined__gte=since), "date_joined")
    revenue = _daily(_paid_orders().filter(created_at__gte=since), "created_at", "amount_paise")
    days = [start + timedelta(days=i) for i in range(CHART_DAYS)]
    max_s = max([signups.get(d, 0) for d in days] + [1])
    max_r = max([revenue.get(d, 0) for d in days] + [1])
    bars = []
    for i, day in enumerate(days):
        s, r = signups.get(day, 0), revenue.get(day, 0)
        s_h, r_h = round(s / max_s * 96, 1), round(r / max_r * 96, 1)
        # SVG viewBox is 300 wide x 100 tall per chart: 10 units per day, bar 7 units wide, bottom-aligned.
        bars.append({
            "day": day, "x": i * 10 + 1.5,
            "signups": s, "s_h": s_h, "s_y": 100 - s_h,
            "revenue": r / 100, "r_h": r_h, "r_y": 100 - r_h,
        })
    return {
        "bars": bars,
        "signups_total": sum(b["signups"] for b in bars),
        "revenue_total": sum(b["revenue"] for b in bars),
        "start": start,
        "end": today,
    }


def _quick_links():
    links = []
    for name, label in (("users", "Users"), ("grants", "Free access"), ("orders", "Orders"), ("posts", "Posts queue"),
                        ("connected", "Connected accounts"), ("system", "System health"), ("settings", "Settings"),
                        ("audit", "Audit log")):
        try:
            links.append({"label": label, "url": reverse(f"control:{name}")})
        except NoReverseMatch:
            continue
    return links


@control_required
def home(request):
    now = timezone.now()
    today = timezone.localdate()
    return render(request, "control/home.html", {
        "kpi": _kpis(now, today),
        "chart": _chart(now, today),
        "audit_entries": AuditLog.objects.all()[:10],
        "quick_links": _quick_links(),
    })


urlpatterns = [path("", home, name="home")]
