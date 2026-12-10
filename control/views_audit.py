"""Control panel: audit log. Read-only by design: there is no edit or delete anywhere."""

import csv
import json
from datetime import datetime, time, timedelta

from django.core.paginator import Paginator
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import render
from django.urls import path
from django.utils import timezone
from django.views.decorators.http import require_GET

from . import security
from .models import AuditLog
from .security import control_required

PER_PAGE = 50


def _date(value):
    try:
        return datetime.strptime(str(value or "").strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


def _filtered(request):
    g = request.GET
    f = {k: (g.get(k) or "").strip() for k in ("actor", "action", "success", "since", "until", "q")}
    qs = AuditLog.objects.all()
    if f["actor"]:
        qs = qs.filter(actor_email__icontains=f["actor"])
    if f["action"]:
        qs = qs.filter(action__startswith=f["action"])
    if f["success"] in ("yes", "no"):
        qs = qs.filter(success=f["success"] == "yes")
    tz = timezone.get_current_timezone()
    since, until = _date(f["since"]), _date(f["until"])
    if since:
        qs = qs.filter(at__gte=datetime.combine(since, time.min, tzinfo=tz))
    if until:
        qs = qs.filter(at__lt=datetime.combine(until + timedelta(days=1), time.min, tzinfo=tz))
    if f["q"]:
        qs = qs.filter(
            Q(target__icontains=f["q"]) | Q(actor_email__icontains=f["q"]) | Q(ip__icontains=f["q"])
            | Q(action__icontains=f["q"]) | Q(details__icontains=f["q"])
        )
    return qs, f


def _cell(value) -> str:
    # Stop spreadsheet formula injection: actor/target/user agent can carry attacker text.
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


@control_required
@require_GET  # read-only page: nothing here can change or remove an entry
def audit_view(request):
    qs, f = _filtered(request)
    if request.GET.get("export") == "csv":
        security.audit(request, "audit.export", "audit", filters={k: v for k, v in f.items() if v})
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="audit-{timezone.localdate():%Y%m%d}.csv"'
        writer = csv.writer(response)
        writer.writerow(["at", "actor", "action", "target", "success", "ip", "user_agent", "details"])
        for row in qs.iterator():
            writer.writerow([_cell(v) for v in (
                row.at.isoformat(), row.actor_email, row.action, row.target, "yes" if row.success else "no",
                row.ip, row.user_agent, json.dumps(row.details, sort_keys=True, default=str),
            )])
        return response
    params = request.GET.copy()
    params.pop("page", None)
    params.pop("export", None)
    return render(request, "control/audit/index.html", {
        "page": Paginator(qs, PER_PAGE).get_page(request.GET.get("page")),
        "f": f,
        "query": params.urlencode(),
    })


urlpatterns = [path("audit/", audit_view, name="audit")]
