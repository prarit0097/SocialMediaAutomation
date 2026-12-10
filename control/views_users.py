"""Control panel: customers (users, orders & payments, leads).

Money never moves from here: orders are read-only and link to the Razorpay dashboard.
"""

import csv
from datetime import date, timedelta

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.paginator import Paginator
from django.db.models import Count, IntegerField, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce, Lower
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.models import HomepageLead, UserProfile
from core.constants import POST_STATUS_PROCESSING
from dashboard.models import SubscriptionOrder
from integrations.models import ConnectedAccount
from publishing.models import OUTCOME_UNKNOWN, WAITING_STATES, ScheduledPost

from . import security
from .models import AccessGrant
from .security import control_required, stepup_required
from .user_sessions import sign_out_everywhere

User = get_user_model()
PER_PAGE = 50
PLANS = (UserProfile.SUBSCRIPTION_PLAN_TRIAL, UserProfile.SUBSCRIPTION_PLAN_MONTHLY, UserProfile.SUBSCRIPTION_PLAN_YEARLY)
RAZORPAY_DASHBOARD = "https://dashboard.razorpay.com/app"
IN_FLIGHT_POST_STATES = [*WAITING_STATES, POST_STATUS_PROCESSING, OUTCOME_UNKNOWN]


def _count_of(model, fk: str):
    # Correlated subquery instead of two joined Count(distinct) annotations (row explosion on big tables).
    sub = model.objects.filter(**{fk: OuterRef("pk")}).order_by().values(fk).annotate(n=Count("pk")).values("n")
    return Coalesce(Subquery(sub, output_field=IntegerField()), Value(0))


# ---- helpers -----------------------------------------------------------------

def _cell(value) -> str:
    # Stop spreadsheet formula injection from user-entered names/emails.
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def _csv(filename: str, header, rows) -> HttpResponse:
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    writer = csv.writer(response)
    writer.writerow(header)
    for row in rows:
        writer.writerow([_cell(v) for v in row])
    return response


def _page(request, qs):
    return Paginator(qs, PER_PAGE).get_page(request.GET.get("page"))


def _query_without_page(request) -> str:
    params = request.GET.copy()
    params.pop("page", None)
    params.pop("export", None)
    return params.urlencode()


def _full_access(user) -> bool:
    try:
        from .access import has_full_access  # lazy: owned by the grants team

        return bool(has_full_access(user))
    except Exception:  # noqa: BLE001 - a display badge must never break the page
        return False


def _comp_emails() -> set[str]:
    today = timezone.localdate()
    grants = AccessGrant.objects.filter(revoked_at__isnull=True).filter(
        Q(expires_on__isnull=True) | Q(expires_on__gte=today)
    )
    return {e.lower() for e in grants.values_list("email", flat=True)} | security.owner_emails()


def _rupees(paise) -> str:
    return f"{(paise or 0) / 100:,.2f}"


# ---- users -------------------------------------------------------------------

def _users_queryset(request):
    today = timezone.localdate()
    qs = (
        User.objects.select_related("profile")
        .annotate(
            accounts_count=_count_of(ConnectedAccount, "user"),
            posts_count=_count_of(ScheduledPost, "owner"),
        )
        .order_by("-date_joined", "-id")
    )
    q = (request.GET.get("q") or "").strip()
    if q:
        qs = qs.filter(
            Q(email__icontains=q) | Q(username__icontains=q) | Q(first_name__icontains=q) | Q(last_name__icontains=q)
            | Q(profile__first_name__icontains=q) | Q(profile__last_name__icontains=q)
        )
    flt = request.GET.get("filter") or ""
    paid = [UserProfile.SUBSCRIPTION_PLAN_MONTHLY, UserProfile.SUBSCRIPTION_PLAN_YEARLY]
    if flt == "paid":
        qs = qs.filter(profile__subscription_plan__in=paid, profile__subscription_expires_on__gte=today)
    elif flt == "trial":
        qs = qs.filter(profile__subscription_plan=UserProfile.SUBSCRIPTION_PLAN_TRIAL, profile__subscription_expires_on__gte=today)
    elif flt == "expired":
        qs = qs.filter(profile__subscription_expires_on__lt=today)
    elif flt == "complimentary":
        qs = qs.annotate(email_lower=Lower("email")).filter(email_lower__in=_comp_emails())
    elif flt == "inactive":
        qs = qs.filter(is_active=False)
    return qs, q, flt


@control_required
def users_view(request):
    qs, q, flt = _users_queryset(request)
    if request.GET.get("export") == "csv":
        security.audit(request, "users.export", "users", filter=flt, q=q)
        rows = (
            (
                u.email, u.get_full_name(), u.date_joined.date(), u.last_login or "",
                getattr(getattr(u, "profile", None), "subscription_plan", ""),
                getattr(getattr(u, "profile", None), "subscription_status", ""),
                getattr(getattr(u, "profile", None), "subscription_expires_on", ""),
                u.accounts_count, u.posts_count, "active" if u.is_active else "inactive",
            )
            for u in qs.iterator()
        )
        return _csv(
            "postzyo-users.csv",
            ["email", "name", "joined", "last_login", "plan", "status", "expires_on", "connected_accounts", "posts", "login"],
            rows,
        )
    page = _page(request, qs)
    for u in page.object_list:
        u.full_access = _full_access(u)
    return render(request, "control/users/list.html", {
        "page": page, "q": q, "flt": flt, "qs_nopage": _query_without_page(request), "today": timezone.localdate(),
    })


@control_required
def user_detail_view(request, pk):
    user = get_object_or_404(User, pk=pk)
    profile, _ = UserProfile.objects.get_or_create(user=user)
    return render(request, "control/users/detail.html", {
        "u": user,
        "profile": profile,
        "plans": PLANS,
        "full_access": _full_access(user),
        "is_owner": security.is_owner_email(user.email),
        "orders": SubscriptionOrder.objects.filter(user=user)[:50],
        "accounts": user.connected_accounts.all().order_by("platform", "page_name"),
        "posts": ScheduledPost.objects.filter(owner=user).select_related("account").order_by("-scheduled_for")[:20],
        "posts_count": ScheduledPost.objects.filter(owner=user).count(),
        "grants": AccessGrant.objects.filter(email__iexact=user.email) if user.email else [],
    })


@stepup_required
@require_POST
def user_action_view(request, pk):
    user = get_object_or_404(User, pk=pk)
    action = request.POST.get("action", "")
    target = f"user:{user.pk}:{user.email}"
    back = redirect("control:users_detail", pk=user.pk)
    owner = security.is_owner_email(user.email)

    if action == "set_plan":
        plan = request.POST.get("plan", "")
        try:
            expires = date.fromisoformat(request.POST.get("expires_on", ""))
        except ValueError:
            expires = None
        if plan not in PLANS or not expires:
            messages.error(request, "Pick a plan and a valid expiry date.")
            return back
        profile, _ = UserProfile.objects.get_or_create(user=user)
        before = (profile.subscription_plan, str(profile.subscription_expires_on))
        profile.subscription_plan, profile.subscription_expires_on = plan, expires
        profile.refresh_subscription_state(commit=False)
        profile.save()  # post_save clears the subscription cache, so it applies at once
        security.audit(request, "users.set_plan", target, before=list(before), plan=plan, expires_on=str(expires))
        messages.success(request, f"Plan set to {plan} until {expires:%d %b %Y}.")
    elif action == "extend":
        try:
            days = int(request.POST.get("days", ""))
        except ValueError:
            days = 0
        if not 1 <= days <= 3650:
            messages.error(request, "Days must be between 1 and 3650.")
            return back
        profile, _ = UserProfile.objects.get_or_create(user=user)
        before = profile.subscription_expires_on
        profile.subscription_expires_on = max(before or timezone.localdate(), timezone.localdate()) + timedelta(days=days)
        profile.refresh_subscription_state(commit=False)
        profile.save()
        security.audit(request, "users.extend", target, days=days, before=str(before), expires_on=str(profile.subscription_expires_on))
        messages.success(request, f"Extended by {days} days, now until {profile.subscription_expires_on:%d %b %Y}.")
    elif action in ("deactivate", "reactivate"):
        if action == "deactivate" and owner:
            messages.error(request, "Owner accounts cannot be deactivated.")
            return back
        user.is_active = action == "reactivate"
        user.save(update_fields=["is_active"])
        # Django's ModelBackend refuses inactive users on every request, so open sessions stop at once.
        security.audit(request, f"users.{action}", target)
        messages.success(request, "Login disabled." if action == "deactivate" else "Login enabled again.")
    elif action == "signout":
        if owner or user.is_staff or user.is_superuser:
            messages.error(request, "Owner and staff accounts cannot be signed out here.")
            return back
        sign_out_everywhere(user)  # credentials untouched; see control/user_sessions.py
        security.audit(request, "users.signout_all", target)
        messages.success(request, "Signed out of every session.")
    elif action == "delete":
        if owner or user.is_staff or user.is_superuser:
            security.audit(request, "users.delete", target, success=False, reason="protected")
            messages.error(request, "Owner and staff accounts cannot be deleted here.")
            return back
        typed = (request.POST.get("confirm_email") or "").strip().lower()
        if not user.email or typed != user.email.lower():
            messages.error(request, "Type the user's email exactly to confirm deletion.")
            return back
        paid_orders = SubscriptionOrder.objects.filter(user=user, status=SubscriptionOrder.STATUS_VERIFIED).count()
        in_flight = ScheduledPost.objects.filter(owner=user, status__in=IN_FLIGHT_POST_STATES).count()
        if paid_orders or in_flight:
            security.audit(request, "users.delete", target, success=False, reason="has_history",
                           paid_orders=paid_orders, in_flight_posts=in_flight)
            messages.error(request, (
                f"Not deleted: this user has {paid_orders} paid order(s) and {in_flight} post(s) still being delivered. "
                "Deleting would erase payment history and in-flight posts. Deactivate the account instead."
            ))
            return back
        order_count = SubscriptionOrder.objects.filter(user=user).count()
        user.delete()
        security.audit(request, "users.delete", target, orders_deleted=order_count)
        messages.success(request, f"Deleted {target.split(':', 2)[2]} and all their data.")
        return redirect("control:users")
    else:
        messages.error(request, "Unknown action.")
    return back


# ---- orders ------------------------------------------------------------------

def _orders_queryset(request):
    qs = SubscriptionOrder.objects.select_related("user").order_by("-created_at", "-id")
    status = request.GET.get("status") or ""
    if status == "refunded":
        qs = qs.filter(refunded_at__isnull=False)
    elif status in (SubscriptionOrder.STATUS_PENDING, SubscriptionOrder.STATUS_VERIFIED):
        qs = qs.filter(status=status)
    cycle = request.GET.get("cycle") or ""
    if cycle:
        qs = qs.filter(billing_cycle__iexact=cycle)
    q = (request.GET.get("q") or "").strip()
    if q:
        qs = qs.filter(Q(order_id__icontains=q) | Q(razorpay_payment_id__icontains=q) | Q(user__email__icontains=q))
    for key, lookup in (("start", "created_at__date__gte"), ("end", "created_at__date__lte")):
        try:
            qs = qs.filter(**{lookup: date.fromisoformat(request.GET.get(key, ""))})
        except ValueError:
            pass
    return qs, {"status": status, "cycle": cycle, "q": q, "start": request.GET.get("start", ""), "end": request.GET.get("end", "")}


def _order_totals():
    # shortcut: sums paise across currencies (all orders are INR today); split by currency if others are added.
    paid = SubscriptionOrder.objects.filter(status=SubscriptionOrder.STATUS_VERIFIED, refunded_at__isnull=True)
    month_start = timezone.localdate().replace(day=1)
    refunded = SubscriptionOrder.objects.filter(refunded_at__isnull=False)
    return {
        "month": _rupees(paid.filter(created_at__date__gte=month_start).aggregate(s=Sum("amount_paise"))["s"]),
        "all_time": _rupees(paid.aggregate(s=Sum("amount_paise"))["s"]),
        "paid_count": paid.count(),
        "refund_total": _rupees(refunded.aggregate(s=Sum("amount_paise"))["s"]),
        "refund_count": refunded.count(),
    }


def _razorpay_link(order) -> str:
    if order.razorpay_payment_id:
        return f"{RAZORPAY_DASHBOARD}/payments/{order.razorpay_payment_id}"
    return f"{RAZORPAY_DASHBOARD}/orders/{order.order_id}"


@control_required
def orders_view(request):
    qs, filters = _orders_queryset(request)
    if request.GET.get("export") == "csv":
        security.audit(request, "orders.export", "orders", **filters)
        rows = (
            (o.order_id, o.user.email, o.plan_key, o.billing_cycle, o.amount_paise or "", o.currency, o.status,
             o.razorpay_payment_id, o.created_at, o.consumed_at or "", o.refunded_at or "")
            for o in qs.iterator()
        )
        return _csv(
            "postzyo-orders.csv",
            ["order_id", "email", "plan", "cycle", "amount_paise", "currency", "status", "payment_id", "created", "consumed", "refunded"],
            rows,
        )
    page = _page(request, qs)
    cycles = SubscriptionOrder.objects.order_by().values_list("billing_cycle", flat=True).distinct()
    return render(request, "control/users/orders.html", {
        "page": page, "f": filters, "totals": _order_totals(), "cycles": sorted(set(cycles)),
        "qs_nopage": _query_without_page(request),
    })


@control_required
def order_detail_view(request, pk):
    order = get_object_or_404(SubscriptionOrder.objects.select_related("user"), pk=pk)
    return render(request, "control/users/order_detail.html", {
        "o": order, "amount": _rupees(order.amount_paise) if order.amount_paise is not None else "", "razorpay_url": _razorpay_link(order),
    })


# ---- leads -------------------------------------------------------------------

@control_required
def leads_view(request):
    qs = HomepageLead.objects.all()
    q = (request.GET.get("q") or "").strip()
    if q:
        qs = qs.filter(Q(email__icontains=q) | Q(name__icontains=q))
    if request.GET.get("export") == "csv":
        security.audit(request, "leads.export", "leads", q=q)
        return _csv("postzyo-leads.csv", ["name", "email", "created"], ((l.name, l.email, l.created_at) for l in qs.iterator()))
    return render(request, "control/users/leads.html", {"page": _page(request, qs), "q": q, "qs_nopage": _query_without_page(request)})


@stepup_required
@require_POST
def lead_delete_view(request, pk):
    lead = get_object_or_404(HomepageLead, pk=pk)
    security.audit(request, "leads.delete", f"lead:{lead.pk}:{lead.email}")
    lead.delete()
    messages.success(request, "Lead deleted.")
    return redirect("control:leads")


urlpatterns = [
    path("users/", users_view, name="users"),
    path("users/<int:pk>/", user_detail_view, name="users_detail"),
    path("users/<int:pk>/action/", user_action_view, name="users_action"),
    path("orders/", orders_view, name="orders"),
    path("orders/<int:pk>/", order_detail_view, name="orders_detail"),
    path("leads/", leads_view, name="leads"),
    path("leads/<int:pk>/delete/", lead_delete_view, name="leads_delete"),
]
