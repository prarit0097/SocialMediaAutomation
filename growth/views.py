import re

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import IntegrityError
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods

from core.throttle import _atomic_hit, is_ip_rate_limited

from .audit import AuditError, normalize_handle, run_audit
from .models import BioPage, PublicAudit
from .pdf import build_audit_pdf

SLUG_RE = re.compile(r"^[a-z0-9._-]{3,30}$")
_url_ok = URLValidator(schemes=["http", "https"])


# ---------- Free Instagram audit ----------


@require_http_methods(["GET", "POST"])
def free_instagram_audit(request):
    ctx = {}
    if request.method == "GET":
        ctx["handle"] = request.GET.get("handle", "")
        return render(request, "growth/audit.html", ctx)

    raw = request.POST.get("handle", "")
    ctx["handle"] = raw
    # Honeypot: real visitors never fill the hidden "website" field.
    if request.POST.get("website"):
        ctx["error"] = "Please try again."
        return render(request, "growth/audit.html", ctx, status=400)
    handle = normalize_handle(raw)
    if not handle:
        ctx["error"] = "Enter a valid Instagram handle, like @postzyo."
        return render(request, "growth/audit.html", ctx, status=400)
    if is_ip_rate_limited(request, "free_audit_min", "3/m") or is_ip_rate_limited(request, "free_audit_day", "15/d"):
        ctx["error"] = "You've run a lot of audits. Please wait a bit and try again."
        return render(request, "growth/audit.html", ctx, status=429)
    hits = _atomic_hit("ratelimit:free_audit_global", 3600)
    if hits is not None and hits > settings.FREE_AUDIT_GLOBAL_HOURLY_LIMIT:
        ctx["error"] = "The free audit is very busy right now. Please try again in an hour."
        return render(request, "growth/audit.html", ctx, status=429)
    try:
        run_audit(handle)
    except AuditError as exc:
        ctx["error"] = str(exc)
        return render(request, "growth/audit.html", ctx, status=422)
    return redirect("free_instagram_audit_report", handle=handle)


def _audit_or_404(handle: str) -> PublicAudit:
    if not normalize_handle(handle):
        raise Http404
    return get_object_or_404(PublicAudit, handle=handle.lower())


@require_GET
def free_instagram_audit_report(request, handle):
    audit = _audit_or_404(handle)
    report = audit.data
    return render(
        request,
        "growth/audit_report.html",
        {
            "audit": audit,
            "report": report,
            "score_deg": round(report.get("score", 0) * 3.6),
            "report_url": request.build_absolute_uri(),
        },
    )


@require_GET
def free_instagram_audit_pdf(request, handle):
    audit = _audit_or_404(handle)
    if is_ip_rate_limited(request, "free_audit_pdf", "30/h"):
        return HttpResponse("Too many downloads. Please try again later.", status=429, content_type="text/plain")
    url = request.build_absolute_uri(reverse("free_instagram_audit_report", kwargs={"handle": audit.handle}))
    response = HttpResponse(build_audit_pdf(audit.data, url), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="postzyo-audit-{audit.handle}.pdf"'
    return response


# ---------- Link in bio ----------


def _clean_links(post) -> tuple[list[dict], list[str]]:
    links, errors = [], []
    for i in range(BioPage.MAX_LINKS):
        title = post.get(f"link_title_{i}", "").strip()[:60]
        url = post.get(f"link_url_{i}", "").strip()[:500]
        if not title and not url:
            continue
        if url and not re.match(r"^https?://", url, re.I):
            url = "https://" + url
        try:
            _url_ok(url)
        except ValidationError:
            errors.append(f"Link {i + 1}: enter a valid web address.")
            continue
        links.append({"title": title or url, "url": url})
    return links, errors


@login_required
@require_http_methods(["GET", "POST"])
def link_in_bio_editor(request):
    page = BioPage.objects.filter(user=request.user).first()
    live_slug = page.slug if page else ""  # share link must not follow an unsaved (maybe invalid) address
    errors = []
    if request.method == "POST":
        slug = request.POST.get("slug", "").strip().lstrip("@").lower()
        display_name = request.POST.get("display_name", "").strip()[:60]
        links, errors = _clean_links(request.POST)
        if not SLUG_RE.match(slug):
            errors.insert(0, "Page address must be 3 to 30 characters: letters, numbers, dot, dash or underscore.")
        if not display_name:
            errors.insert(0, "Add a display name.")
        theme = request.POST.get("theme", "sunrise")
        if theme not in dict(BioPage.THEME_CHOICES):
            theme = "sunrise"
        page = page or BioPage(user=request.user)
        page.slug, page.display_name = slug, display_name
        page.bio = request.POST.get("bio", "").strip()[:300]
        page.theme, page.links = theme, links
        page.is_published = request.POST.get("is_published") == "on"
        if not errors:
            if BioPage.objects.filter(slug=slug).exclude(user=request.user).exists():
                errors.append("That page address is taken. Try another one.")
            else:
                try:
                    page.save()
                except IntegrityError:
                    errors.append("That page address is taken. Try another one.")
                else:
                    return redirect(f"{reverse('link_in_bio')}?saved=1")
    if page is None:
        local = re.sub(r"[^a-z0-9._-]", "", (request.user.email or request.user.username).split("@")[0].lower())[:30]
        page = BioPage(display_name=request.user.get_full_name() or local, slug=local if len(local) >= 3 else "")
    rows = list(page.links or [])
    rows += [{"title": "", "url": ""}] * (BioPage.MAX_LINKS - len(rows))
    return render(
        request,
        "growth/link_in_bio_editor.html",
        {
            "page": page,
            "rows": rows,
            "visible_rows": max(3, len(page.links or []) + 1),
            "themes": BioPage.THEME_CHOICES,
            "errors": errors,
            "saved": request.GET.get("saved") == "1",
            "public_url": request.build_absolute_uri(reverse("bio_page", kwargs={"slug": live_slug})) if live_slug else "",
        },
        status=400 if errors else 200,
    )


@require_GET
def bio_page(request, slug):
    page = get_object_or_404(BioPage, slug=slug.lower(), is_published=True)
    return render(request, "growth/bio_page.html", {"page": page})
