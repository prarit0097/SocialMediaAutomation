from urllib.parse import urlencode
import secrets

import requests
from django.core.exceptions import NON_FIELD_ERRORS
from django.forms.utils import ErrorDict
from django.conf import settings
from django.contrib.auth import get_user_model, login, logout
from django.contrib.auth.views import LoginView
from django.core.cache import cache
from django.core.mail import EmailMultiAlternatives
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.html import escape
from django.views.decorators.http import require_POST

from core.throttle import (
    is_ip_rate_limited,
    is_login_locked,
    note_login_failure,
    reset_login_failures,
)

from .forms import HelpRequestForm
from .models import TRIAL_PERIOD_DAYS, UserProfile
from .pixel import queue_pixel_event
from .subscriptions import SUBSCRIPTION_PLAN_CONFIG


def _post_login_redirect_name(user) -> str:
    from control.access import has_full_access

    if has_full_access(user):
        return "dashboard:home"
    profile, _ = UserProfile.objects.get_or_create(user=user)
    profile.refresh_subscription_state()
    if profile.subscription_status == UserProfile.SUBSCRIPTION_STATUS_ACTIVE:
        return "dashboard:home"
    return "dashboard:subscription"


class AdminLoginView(LoginView):
    template_name = "accounts/login.html"
    redirect_authenticated_user = True

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["google_signup_ready"] = _google_signup_ready()
        return context

    def _attempted_username(self) -> str:
        return str(self.request.POST.get("username") or "")

    def post(self, request, *args, **kwargs):
        # Brute-force lockout: too many failed attempts from one IP or for one username.
        if is_login_locked(request, self._attempted_username()):
            # Unbound form: a bound one would run authenticate() and leak whether the password was right.
            form = self.form_class(request, initial={"username": self._attempted_username()})
            form._errors = ErrorDict(
                {
                    NON_FIELD_ERRORS: form.error_class(
                        ["Too many failed login attempts. Please wait a few minutes and try again."],
                        error_class="nonfield",
                    )
                }
            )
            return self.render_to_response(self.get_context_data(form=form))
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        reset_login_failures(self.request, self._attempted_username())
        response = super().form_valid(form)
        _set_persistent_session(self.request)
        queue_pixel_event(self.request, "Login", {"method": "password"}, custom=True)
        return response

    def form_invalid(self, form):
        note_login_failure(self.request, self._attempted_username())
        return super().form_invalid(form)

    def get_success_url(self):
        # Honor a safe ?next= (LoginView validates host/scheme); otherwise the usual landing.
        return self.get_redirect_url() or reverse(_post_login_redirect_name(self.request.user))


def landing_page(request):
    if request.user.is_authenticated:
        return redirect(_post_login_redirect_name(request.user))
    return render(
        request,
        "accounts/landing.html",
        {"plans": SUBSCRIPTION_PLAN_CONFIG, "trial_days": TRIAL_PERIOD_DAYS},
    )


def pricing_view(request):
    return render(
        request,
        "accounts/pricing.html",
        {"plans": SUBSCRIPTION_PLAN_CONFIG, "trial_days": TRIAL_PERIOD_DAYS},
    )


def _legal_page_context(page_key: str, builtin: bool = False) -> dict:
    support_email = settings.HELP_SUPPORT_EMAIL
    pages = {
        "privacy_policy": {
            "eyebrow": "Legal | Privacy",
            "last_updated": "10 December 2026",
            "title": "Privacy Policy",
            "intro": "This policy explains how Postzyo collects, uses, stores, and protects account, scheduling, and analytics data when users access the platform.",
            "sections": [
                {
                    "heading": "Information We Collect",
                    "points": [
                        "Account identity data such as name, email address, and Google profile picture used for login and workspace identity.",
                        "Name, email address, and submission time when a visitor requests an email follow-up through the homepage assistant. We do not store the visitor's assistant questions as chat history.",
                        "Connected Meta asset data such as Facebook Page IDs, Instagram Business account IDs, page names, token metadata, and encrypted access tokens.",
                        "Operator-generated content such as scheduled post captions, media URLs, uploaded media files, planning items, and workspace settings.",
                        "Analytics and automation records such as insight snapshots, publishing logs, retry states, token health states, and queue execution metadata.",
                    ],
                },
                {
                    "heading": "How We Use Information",
                    "points": [
                        "To authenticate users and maintain secure access to the Postzyo workspace.",
                        "To follow up about Postzyo when a visitor gives permission through the homepage assistant.",
                        "To connect Meta assets, publish scheduled content, store insights snapshots, and generate profile-specific recommendations.",
                        "To monitor system health, diagnose failures, prevent duplicate tasks, and improve automation reliability.",
                        "To comply with platform, security, legal, and audit requirements where applicable.",
                    ],
                },
                {
                    "heading": "How We Protect Information",
                    "points": [
                        "Sensitive Meta access tokens are stored in encrypted form inside the application data layer.",
                        "Postzyo is served over HTTPS, with secure cookies and HSTS enabled.",
                        "Operational access is restricted to authorized users and infrastructure administrators responsible for support, reliability, and security.",
                    ],
                },
                {
                    "heading": "Data Sharing",
                    "points": [
                        "Postzyo does not sell operator or customer data.",
                        "Data may be processed through service providers required for app operation, including hosting, database, queueing, authentication, payment, AI, and Meta platform integrations.",
                        "Data may be disclosed if required by law, legal process, or a legitimate platform security obligation.",
                    ],
                },
                {
                    "heading": "Data Retention",
                    "points": [
                        "User account data, scheduled content, insight snapshots, and automation records are retained for as long as required to operate the service, troubleshoot issues, maintain historical analytics, and satisfy legal obligations.",
                        "Users may request deletion of account-linked data through the Data Deletion page and support contact listed below.",
                        "Visitors can withdraw an email follow-up request or ask us to delete the contact details they submitted by emailing the support contact.",
                    ],
                },
            ],
        },
        "terms": {
            "eyebrow": "Legal | Terms",
            "last_updated": "10 December 2026",
            "title": "Terms of Service",
            "intro": "These terms govern access to Postzyo, including Meta connection workflows, social publishing automation, analytics storage, and AI-assisted recommendations.",
            "sections": [
                {
                    "heading": "Service Scope",
                    "points": [
                        "Postzyo provides tools for connecting Meta assets, scheduling and publishing social media posts, storing analytics snapshots, and generating operational recommendations.",
                        "Features may evolve over time, and some capabilities depend on third-party platform availability, permissions, rate limits, and policy approval.",
                    ],
                },
                {
                    "heading": "User Responsibilities",
                    "points": [
                        "Users must provide accurate account information and maintain control over connected Meta and Google accounts.",
                        "Users are responsible for ensuring they have rights to publish uploaded media, captions, and campaign content.",
                        "Users must not use Postzyo for unlawful, fraudulent, abusive, spam, or policy-violating automation.",
                    ],
                },
                {
                    "heading": "Third-Party Platforms",
                    "points": [
                        "Postzyo depends on third-party services such as Meta, Google, hosting providers, payment providers, and AI providers.",
                        "Feature availability, performance, or limits may change when upstream providers change APIs, rate limits, permissions, or policies.",
                    ],
                },
                {
                    "heading": "Availability and Limits",
                    "points": [
                        "The service is provided on a commercially reasonable basis, but uninterrupted availability is not guaranteed.",
                        "Temporary delays can occur due to upstream API throttling, token expiry, infrastructure maintenance, or scheduled deployments.",
                    ],
                },
                {
                    "heading": "Free Trial, Billing and Refunds",
                    "points": [
                        "New accounts receive a free trial. No payment is required to start it, and access is locked when it ends until a paid plan is purchased.",
                        "Paid plans are prepaid for a fixed term (monthly or yearly) at the prices shown on the Pricing page, charged in Indian Rupees through Razorpay.",
                        "Plans do not renew automatically. Access continues until the end of the paid term, and you can buy a new term at any time to continue.",
                        "All payments are non-refundable, including for partially used terms, unless a refund is required by applicable law.",
                        "If a payment is charged twice or charged without activating your plan, contact support with the payment ID and we will correct or refund the duplicate charge.",
                    ],
                },
                {
                    "heading": "Termination",
                    "points": [
                        "Access may be suspended or terminated if a user violates these terms, abuses the service, or creates security, legal, or platform risk.",
                        "Users may stop using the service at any time and may request account-related data deletion through the published deletion workflow.",
                    ],
                },
                {
                    "heading": "Governing Law",
                    "points": [
                        "These terms are governed by the laws of India, and disputes are subject to the jurisdiction of the courts of India.",
                        "We may update these terms. The date at the top of this page shows when they last changed, and continued use after a change means you accept the updated terms.",
                    ],
                },
            ],
        },
        "data_deletion": {
            "eyebrow": "Legal | Data Deletion",
            "last_updated": "19 November 2026",
            "title": "User Data Deletion",
            "intro": "Postzyo provides a documented process for requesting deletion of user-linked account data, Meta connection records, and related workspace information.",
            "sections": [
                {
                    "heading": "How to Request Deletion",
                    "points": [
                        f"Send a deletion request from the email address associated with your Postzyo account to {support_email}.",
                        "Use the subject line: Postzyo Data Deletion Request.",
                        "Include your account email address and any connected workspace identifiers that help us locate the correct account.",
                        "For details submitted through the homepage assistant, contact us from the email address you shared and ask to delete your follow-up request. A Postzyo account is not required.",
                    ],
                },
                {
                    "heading": "What We Delete",
                    "points": [
                        "User profile details stored in Postzyo, including Google-linked profile metadata kept by the app.",
                        "Connected Meta account records, encrypted token records, scheduling data, planning items, and stored insight snapshots associated with the account when deletion is approved.",
                        "Operational logs may be retained where required for fraud prevention, security analysis, legal compliance, or financial record-keeping.",
                    ],
                },
                {
                    "heading": "Processing Window",
                    "points": [
                        "Deletion requests are reviewed manually for identity verification and safety.",
                        "Approved requests are generally processed within 7 to 15 business days, depending on system scope and legal retention requirements.",
                    ],
                },
                {
                    "heading": "Important Notes",
                    "points": [
                        "Deleting Postzyo data does not automatically delete data held directly by Meta, Google, or other third-party providers.",
                        "Users may also need to remove Postzyo access from connected Meta or Google account settings separately.",
                    ],
                },
            ],
        },
    }
    context = pages[page_key]
    if not builtin:
        from .site_content import legal_override

        context.update(legal_override(page_key))  # owner control panel edits, if any
    context["support_email"] = support_email
    return context


def privacy_policy_view(request):
    return render(request, "accounts/legal_page.html", _legal_page_context("privacy_policy"))


def terms_view(request):
    return render(request, "accounts/legal_page.html", _legal_page_context("terms"))


def data_deletion_view(request):
    return render(request, "accounts/legal_page.html", _legal_page_context("data_deletion"))


def _help_request_email_body(form: HelpRequestForm) -> tuple[str, str]:
    data = form.cleaned_data
    topic = dict(form.fields["topic"].choices).get(data["topic"], data["topic"])
    priority = dict(form.fields["priority"].choices).get(data["priority"], data["priority"])
    page_url = data.get("page_url") or "Not provided"
    html_data = {key: escape(value) for key, value in data.items()}
    html_topic = escape(topic)
    html_priority = escape(priority)
    html_page_url = escape(page_url)
    plain = (
        "New Postzyo help request\n\n"
        f"Name: {data['name']}\n"
        f"Email: {data['email']}\n"
        f"Topic: {topic}\n"
        f"Priority: {priority}\n"
        f"Page or issue URL: {page_url}\n\n"
        "Message:\n"
        f"{data['message']}\n"
    )
    html = f"""
      <div style="font-family:Arial,sans-serif;background:#f5f7fa;padding:24px;color:#172432;">
        <div style="max-width:680px;margin:0 auto;background:#ffffff;border:1px solid #dfe7ee;border-radius:18px;overflow:hidden;">
          <div style="background:#173548;color:#ffffff;padding:22px 26px;">
            <p style="margin:0 0 6px;font-size:12px;letter-spacing:1.6px;text-transform:uppercase;color:#d8e8f2;">Postzyo Help Desk</p>
            <h1 style="margin:0;font-size:24px;line-height:1.2;">New support request</h1>
          </div>
          <div style="padding:24px 26px;">
            <table style="width:100%;border-collapse:collapse;font-size:14px;">
              <tr><td style="padding:10px;border-bottom:1px solid #edf1f5;font-weight:700;">Name</td><td style="padding:10px;border-bottom:1px solid #edf1f5;">{html_data['name']}</td></tr>
              <tr><td style="padding:10px;border-bottom:1px solid #edf1f5;font-weight:700;">Email</td><td style="padding:10px;border-bottom:1px solid #edf1f5;">{html_data['email']}</td></tr>
              <tr><td style="padding:10px;border-bottom:1px solid #edf1f5;font-weight:700;">Topic</td><td style="padding:10px;border-bottom:1px solid #edf1f5;">{html_topic}</td></tr>
              <tr><td style="padding:10px;border-bottom:1px solid #edf1f5;font-weight:700;">Priority</td><td style="padding:10px;border-bottom:1px solid #edf1f5;">{html_priority}</td></tr>
              <tr><td style="padding:10px;border-bottom:1px solid #edf1f5;font-weight:700;">Page URL</td><td style="padding:10px;border-bottom:1px solid #edf1f5;">{html_page_url}</td></tr>
            </table>
            <h2 style="margin:24px 0 10px;font-size:16px;color:#173548;">Message</h2>
            <div style="white-space:pre-wrap;line-height:1.7;background:#f8fafc;border:1px solid #e5edf3;border-radius:14px;padding:16px;">{html_data['message']}</div>
          </div>
        </div>
      </div>
    """
    return plain, html


def help_view(request):
    submitted = request.GET.get("submitted") == "1"
    if request.method == "POST":
        form = HelpRequestForm(request.POST)
        if form.is_valid():
            # Anti-abuse: honeypot-tripped bots and over-limit IPs get the same
            # generic success page but no email is sent (silent drop).
            help_rate = str(getattr(settings, "HELP_FORM_RATE", "5/h"))
            if form.is_spam() or is_ip_rate_limited(request, "help_form", help_rate):
                return redirect(f"{reverse('help')}?submitted=1")
            plain, html = _help_request_email_body(form)
            topic = dict(form.fields["topic"].choices).get(form.cleaned_data["topic"], "Help request")
            email = EmailMultiAlternatives(
                subject=f"[Postzyo Help] {topic} - {form.cleaned_data['name']}",
                body=plain,
                from_email=settings.DEFAULT_FROM_EMAIL,
                to=[settings.HELP_SUPPORT_EMAIL],
                reply_to=[form.cleaned_data["email"]],
            )
            email.attach_alternative(html, "text/html")
            try:
                email.send()
            except Exception:
                form.add_error(None, "We could not send your request right now. Please try again in a few minutes.")
            else:
                return redirect(f"{reverse('help')}?submitted=1")
    else:
        form = HelpRequestForm(
            initial={
                "name": request.user.get_full_name() if request.user.is_authenticated else "",
                "email": request.user.email if request.user.is_authenticated else "",
                "priority": "normal",
            }
        )

    return render(
        request,
        "accounts/help.html",
        {
            "form": form,
            "submitted": submitted,
            "support_email": settings.HELP_SUPPORT_EMAIL,
        },
    )


def _google_signup_config() -> dict:
    return {
        "client_id": str(getattr(settings, "GOOGLE_OAUTH_CLIENT_ID", "") or "").strip(),
        "client_secret": str(getattr(settings, "GOOGLE_OAUTH_CLIENT_SECRET", "") or "").strip(),
        "redirect_uri": str(getattr(settings, "GOOGLE_OAUTH_REDIRECT_URI", "") or "").strip(),
    }


def _google_signup_ready() -> bool:
    cfg = _google_signup_config()
    return bool(cfg["client_id"] and cfg["client_secret"] and cfg["redirect_uri"])


def _build_unique_username_from_email(email: str) -> str:
    user_model = get_user_model()
    base = (email or "").split("@")[0].strip() or "google_user"
    candidate = base[:150]
    suffix = 1
    while user_model.objects.filter(username=candidate).exists():
        token = f"{base[:130]}_{suffix}"
        candidate = token[:150]
        suffix += 1
    return candidate


def _set_persistent_session(request) -> None:
    request.session.set_expiry(int(getattr(settings, "SESSION_COOKIE_AGE", 1209600)))
    request.session.modified = True


# ?error= carries a code, never free text, so the page can't be used to show arbitrary messages.
SIGNUP_ERROR_MESSAGES = {
    "not_configured": "Google signup is not configured",
    "missing_code": "Google signup failed: missing code or state",
    "invalid_state": "Google signup failed: invalid or expired state",
    "token_error": "Google signup failed: token exchange error",
    "token_rejected": "Google signup failed: token exchange rejected",
    "missing_token": "Google signup failed: missing access token",
    "profile_unavailable": "Google signup failed: unable to load profile",
    "profile_unreadable": "Google signup failed: unable to read profile",
    "unverified_email": "Google signup requires a verified email",
    "admin_account": "This is an admin account. Please sign in with your password.",
    "retry": "Google signup failed: please try again",
    "signups_closed": "New signups are paused right now. Existing customers can still sign in.",
}


def _signup_error_message(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        return ""
    if raw in SIGNUP_ERROR_MESSAGES:
        return SIGNUP_ERROR_MESSAGES[raw]
    # Links issued before codes carried the message text itself; show it only if it is one of ours.
    if raw in SIGNUP_ERROR_MESSAGES.values():
        return raw
    return SIGNUP_ERROR_MESSAGES["retry"]


def _signup_error_redirect(code: str):
    return redirect(f"/signup/?{urlencode({'error': code})}")


def signup_view(request):
    if request.user.is_authenticated:
        return redirect(_post_login_redirect_name(request.user))

    return render(
        request,
        "accounts/signup.html",
        {
            "google_signup_ready": _google_signup_ready(),
            "error": _signup_error_message(request.GET.get("error")),
        },
    )


def google_signup_start(request):
    if request.user.is_authenticated:
        return redirect(_post_login_redirect_name(request.user))

    cfg = _google_signup_config()
    if not (cfg["client_id"] and cfg["client_secret"] and cfg["redirect_uri"]):
        return _signup_error_redirect("not_configured")

    state = secrets.token_urlsafe(24)
    request.session["google_oauth_state"] = state
    request.session.modified = True
    cache.set(f"google_oauth_state:{state}", {"issued": True, "session_key": request.session.session_key}, timeout=600)
    query = urlencode(
        {
            "client_id": cfg["client_id"],
            "redirect_uri": cfg["redirect_uri"],
            "response_type": "code",
            "scope": "openid email profile",
            "access_type": "online",
            "prompt": "select_account",
            "state": state,
        }
    )
    return redirect(f"https://accounts.google.com/o/oauth2/v2/auth?{query}")


def google_signup_callback(request):
    # The owner control panel shares this Google redirect URI; its sign-ins carry a tagged state.
    from control.auth_views import google_callback as control_google_callback, is_control_state

    if is_control_state((request.GET.get("state") or "").strip()):
        return control_google_callback(request)
    if request.user.is_authenticated:
        return redirect(_post_login_redirect_name(request.user))

    code = (request.GET.get("code") or "").strip()
    state = (request.GET.get("state") or "").strip()
    if not code or not state:
        return _signup_error_redirect("missing_code")

    cache_key = f"google_oauth_state:{state}"
    cached_state = cache.get(cache_key)
    cache.delete(cache_key)
    session_state = str(request.session.get("google_oauth_state") or "")
    request.session.pop("google_oauth_state", None)
    request.session.modified = True
    if not cached_state or session_state != state:
        return _signup_error_redirect("invalid_state")

    cfg = _google_signup_config()
    if not (cfg["client_id"] and cfg["client_secret"] and cfg["redirect_uri"]):
        return _signup_error_redirect("not_configured")

    try:
        token_response = requests.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code": code,
                "client_id": cfg["client_id"],
                "client_secret": cfg["client_secret"],
                "redirect_uri": cfg["redirect_uri"],
                "grant_type": "authorization_code",
            },
            timeout=20,
        )
    except requests.RequestException:
        return _signup_error_redirect("token_error")

    if token_response.status_code >= 400:
        return _signup_error_redirect("token_rejected")

    token_payload = token_response.json() if token_response.content else {}
    access_token = (token_payload.get("access_token") or "").strip()
    if not access_token:
        return _signup_error_redirect("missing_token")

    try:
        userinfo_response = requests.get(
            "https://www.googleapis.com/oauth2/v3/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=20,
        )
    except requests.RequestException:
        return _signup_error_redirect("profile_unavailable")

    if userinfo_response.status_code >= 400:
        return _signup_error_redirect("profile_unreadable")

    profile = userinfo_response.json() if userinfo_response.content else {}
    email = str(profile.get("email") or "").strip().lower()
    email_verified = bool(profile.get("email_verified"))
    if not email or not email_verified:
        return _signup_error_redirect("unverified_email")

    from django.db.models import Q

    user_model = get_user_model()
    matches = list(user_model.objects.filter(Q(email__iexact=email) | Q(username=email)))
    # Account-takeover guard: never let Google email-matching log into a PRIVILEGED
    # (staff/superuser) account — those unlock the admin + runtime Meta-credential
    # management, so they must authenticate with their password, not an email match.
    # auth.User.email is NOT unique, so check EVERY match (not just .first()) — the guard
    # must not depend on row ordering. Regular operator Google login stays supported.
    if any(u.is_staff or u.is_superuser for u in matches):
        return _signup_error_redirect("admin_account")
    user = next((u for u in matches if u.email and u.email.lower() == email.lower()), None) or (matches[0] if matches else None)
    first_name = str(profile.get("given_name") or "").strip()
    last_name = str(profile.get("family_name") or "").strip()
    profile_picture_url = str(profile.get("picture") or "").strip()
    is_new_user = not user
    if is_new_user:
        from control.site import signup_allowed

        if not signup_allowed(email):
            return _signup_error_redirect("signups_closed")
        from django.db import IntegrityError, transaction

        username = email
        if len(username) > 150 or user_model.objects.filter(username=username).exists():
            username = _build_unique_username_from_email(email)
        try:
            with transaction.atomic():
                user = user_model(username=username, email=email, first_name=first_name, last_name=last_name)
                user.set_unusable_password()
                user.save()
        except IntegrityError:
            # Lost a concurrent first-time-signup race for this email — resolve to the
            # account the other request created and fall through to the existing path.
            user = (user_model.objects.filter(email__iexact=email).first()
                    or user_model.objects.filter(username=email).first())
            if user is None:
                return _signup_error_redirect("retry")
            if user.is_staff or user.is_superuser:
                return _signup_error_redirect("admin_account")
            is_new_user = False
    if not is_new_user:
        changed = False
        if first_name and user.first_name != first_name:
            user.first_name = first_name
            changed = True
        if last_name and user.last_name != last_name:
            user.last_name = last_name
            changed = True
        if changed:
            user.save(update_fields=["first_name", "last_name"])

    user_profile, created = UserProfile.objects.get_or_create(user=user)
    if created:
        user_profile.activate_trial(commit=False)
    profile_changed = False
    if first_name and user_profile.first_name != first_name:
        user_profile.first_name = first_name
        profile_changed = True
    if last_name and user_profile.last_name != last_name:
        user_profile.last_name = last_name
        profile_changed = True
    if profile_picture_url and user_profile.profile_picture_url != profile_picture_url:
        user_profile.profile_picture_url = profile_picture_url
        profile_changed = True
    user_profile.refresh_subscription_state(commit=False)
    if profile_changed or created:
        user_profile.save()

    login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    _set_persistent_session(request)
    if is_new_user:
        queue_pixel_event(request, "CompleteRegistration", {"method": "google"})
    else:
        queue_pixel_event(request, "Login", {"method": "google"}, custom=True)
    return redirect(_post_login_redirect_name(user))


@require_POST
def logout_view(request):
    logout(request)
    return redirect("login")
