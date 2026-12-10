"""Control panel: free access. Give any email the full plan for N days/months/years or for life.

Grants match by email when access is checked, so they work before the person signs up.
Effective access = the latest end date over all unrevoked grants for that email (see control.access).
"""

from datetime import timedelta

from django import forms
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.paginator import Paginator
from django.db.models import Q
from django.db.models.functions import Lower
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path
from django.utils import timezone

from accounts.models import UserProfile

from . import security
from .models import AccessGrant
from .security import control_required, stepup_required

UNITS = (("days", "Days"), ("months", "Months"), ("years", "Years"), ("lifetime", "Lifetime"))
MODES = (("new", "Start from today"), ("extend", "Extend from current end date"))
STATUSES = ("active", "expired", "revoked", "all")
MAX_AMOUNT = {"days": 3650, "months": 1200, "years": 100}


class GrantForm(forms.Form):
    email = forms.EmailField(max_length=254)
    amount = forms.IntegerField(min_value=1, required=False)
    unit = forms.ChoiceField(choices=UNITS)
    mode = forms.ChoiceField(choices=MODES, initial="new", required=False)
    note = forms.CharField(max_length=255, required=False)

    def clean_email(self):
        email = self.cleaned_data["email"].strip().lower()
        if security.is_owner_email(email):
            raise forms.ValidationError("This is an owner email; it always has lifetime access.")
        return email

    def clean(self):
        data = super().clean()
        unit = data.get("unit")
        amount = data.get("amount")
        if unit and unit != "lifetime":
            if not amount:
                self.add_error("amount", "Enter how many days, months or years.")
            elif amount > MAX_AMOUNT[unit]:
                self.add_error("amount", f"At most {MAX_AMOUNT[unit]} {unit}; use Lifetime instead.")
        return data


def _active_q(today):
    return Q(revoked_at__isnull=True) & (Q(expires_on__isnull=True) | Q(expires_on__gte=today))


def _current_end(email, today):
    """'lifetime', the latest active end date, or None when the email has no active grant."""
    active = AccessGrant.objects.filter(_active_q(today), email__iexact=email)
    if active.filter(expires_on__isnull=True).exists():
        return "lifetime"
    return active.order_by("-expires_on").values_list("expires_on", flat=True).first()


def _end_date(base, amount, unit):
    if unit == "days":
        return base + timedelta(days=amount)
    if unit == "months":
        return UserProfile._add_months(base, amount)
    return UserProfile._add_years(base, amount)


def _render_list(request, form, status=200):
    today = timezone.localdate()
    show = request.GET.get("status") if request.GET.get("status") in STATUSES else "active"
    q = (request.GET.get("q") or "").strip()

    grants = AccessGrant.objects.all()
    if show == "active":
        grants = grants.filter(_active_q(today))
    elif show == "expired":
        grants = grants.filter(revoked_at__isnull=True, expires_on__lt=today)
    elif show == "revoked":
        grants = grants.filter(revoked_at__isnull=False)
    if q:
        grants = grants.filter(Q(email__icontains=q) | Q(note__icontains=q))
    page = Paginator(grants, 50).get_page(request.GET.get("page"))

    rows = list(page.object_list)
    owners = sorted(e for e in security.owner_emails() if not q or q.lower() in e)
    emails = {g.email.lower() for g in rows} | set(owners)
    registered = set(
        get_user_model().objects.annotate(lemail=Lower("email")).filter(lemail__in=emails).values_list("lemail", flat=True)
    )
    for g in rows:
        if g.revoked_at:
            g.state = "revoked"
        elif g.expires_on and g.expires_on < today:
            g.state = "expired"
        else:
            g.state = "active"
        g.has_account = g.email.lower() in registered

    params = request.GET.copy()
    params.pop("page", None)
    return render(
        request,
        "control/grants/list.html",
        {
            "form": form,
            "grants": rows,
            "page": page,
            "owners": [{"email": e, "has_account": e in registered} for e in owners] if show in ("active", "all") else [],
            "show": show,
            "statuses": STATUSES,
            "q": q,
            "query": params.urlencode(),
            "today": today,
        },
        status=status,
    )


@control_required
def grants(request):
    return _render_list(request, GrantForm(initial={"unit": "months", "amount": 1, "mode": "new"}))


@stepup_required
def grants_create(request):
    if request.method != "POST":  # landing here after the step-up code: back to the list
        return redirect("control:grants")
    form = GrantForm(request.POST)
    if not form.is_valid():
        return _render_list(request, form, status=400)
    data = form.cleaned_data
    email, unit, mode = data["email"], data["unit"], data.get("mode") or "new"
    today = timezone.localdate()
    current = _current_end(email, today)

    if unit == "lifetime":
        expires_on = None
    elif mode == "extend" and current == "lifetime":
        messages.error(request, f"{email} already has lifetime access; nothing to extend.")
        return redirect("control:grants")
    else:
        base = current if (mode == "extend" and current) else today
        expires_on = _end_date(base, data["amount"], unit)

    AccessGrant.objects.create(email=email, expires_on=expires_on, note=data.get("note", ""), created_by=request.control_email)
    security.audit(
        request,
        "grants.create",
        email,
        expires_on=expires_on.isoformat() if expires_on else "lifetime",
        amount=data.get("amount") if unit != "lifetime" else None,
        unit=unit,
        mode=mode,
        previous_end=current.isoformat() if hasattr(current, "isoformat") else current,
    )
    until = f"until {expires_on:%b %d, %Y}" if expires_on else "for life"
    messages.success(request, f"{email} now has the full plan free {until}.")
    return redirect("control:grants")


@stepup_required
def grants_revoke(request, pk):
    if request.method != "POST":
        return redirect("control:grants")
    grant = get_object_or_404(AccessGrant, pk=pk)
    if request.POST.get("confirm") != "yes":
        messages.error(request, "Tick the confirm box to revoke.")
        return redirect("control:grants")
    if grant.revoked_at:
        messages.error(request, "That grant was already revoked.")
        return redirect("control:grants")
    grant.revoked_at = timezone.now()
    grant.revoked_by = request.control_email
    grant.save(update_fields=["revoked_at", "revoked_by"])
    security.audit(
        request,
        "grants.revoke",
        grant.email,
        grant_id=grant.pk,
        expires_on=grant.expires_on.isoformat() if grant.expires_on else "lifetime",
    )
    messages.success(request, f"Revoked the grant for {grant.email}.")
    return redirect("control:grants")


urlpatterns = [
    path("grants/", grants, name="grants"),
    path("grants/create/", grants_create, name="grants_create"),
    path("grants/<int:pk>/revoke/", grants_revoke, name="grants_revoke"),
]
