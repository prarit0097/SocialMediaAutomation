"""Control panel: legal pages and blog guides (ContentOverride keys "legal:<page>" and "blog:<slug>").

Section text is edited as plain text: a line starting with "## " opens a section, the lines under it are its
points (legal) or its body (blog). Templates autoescape everything, so no HTML ever reaches the public site.
"""

from datetime import date

from django import forms
from django.conf import settings
from django.contrib import messages
from django.core.validators import URLValidator, validate_slug
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import path, reverse

from accounts.articles import ARTICLES
from accounts.site_content import BLOG_FIELDS, LEGAL_FIELDS, all_articles, image_url, overrides
from accounts.views import _legal_page_context

from . import security
from .models import ContentOverride
from .security import control_required, stepup_required

LEGAL_PAGES = {"privacy_policy": "Privacy Policy", "terms": "Terms of Service", "data_deletion": "Data Deletion"}
IMAGE_DIRS = ("dashboard/landing", "dashboard/blog")
IMAGE_SUFFIXES = {".webp", ".jpg", ".jpeg", ".png"}


# ---- section text <-> structured data ------------------------------------------

def sections_to_text(sections, *, points: bool) -> str:
    blocks = []
    for section in sections:
        heading, body = (section["heading"], "\n".join(section["points"])) if points else section
        blocks.append(f"## {heading}\n{body}")
    return "\n\n".join(blocks)


def parse_sections(text: str, *, points: bool) -> list:
    """'## Heading' lines open sections; legal keeps one point per non-empty line, blog keeps the body text."""
    sections = []
    for line in text.replace("\r\n", "\n").split("\n"):
        if line.startswith("## "):
            sections.append([line[3:].strip(), []])
        elif not sections:
            if line.strip():
                raise forms.ValidationError("Start the text with a section heading line beginning with '## '.")
        else:
            sections[-1][1].append(line.rstrip())
    if not sections:
        raise forms.ValidationError("Add at least one section (a line beginning with '## ').")
    result = []
    for heading, lines in sections:
        if not heading:
            raise forms.ValidationError("Every '## ' line needs a heading.")
        if points:
            items = [line.strip() for line in lines if line.strip()]
            if not items:
                raise forms.ValidationError(f"Section '{heading}' needs at least one point.")
            result.append({"heading": heading, "points": items})
        else:
            body = "\n".join(lines).strip()
            if not body:
                raise forms.ValidationError(f"Section '{heading}' needs some text.")
            result.append([heading, body])
    return result


# ---- forms ---------------------------------------------------------------------

class LegalForm(forms.Form):
    eyebrow = forms.CharField(max_length=120)
    title = forms.CharField(max_length=200)
    last_updated = forms.CharField(max_length=60, help_text="Shown as written, e.g. 11 December 2026.")
    intro = forms.CharField(max_length=2000, widget=forms.Textarea(attrs={"rows": 3}))
    sections = forms.CharField(max_length=100_000, widget=forms.Textarea(attrs={"rows": 24}), strip=False)

    def clean_sections(self):
        return parse_sections(self.cleaned_data["sections"], points=True)


def image_choices():
    found = []
    for folder in IMAGE_DIRS:
        root = settings.BASE_DIR / "static" / folder
        if root.is_dir():
            found += [f"{folder}/{p.name}" for p in sorted(root.iterdir()) if p.suffix.lower() in IMAGE_SUFFIXES]
    return [(p, p) for p in found]


class ArticleForm(forms.Form):
    slug = forms.CharField(max_length=100, required=False)
    title = forms.CharField(max_length=200)
    description = forms.CharField(max_length=400, widget=forms.Textarea(attrs={"rows": 2}))
    image = forms.ChoiceField(required=False)
    image_url = forms.CharField(max_length=500, required=False, help_text="Optional https:// image URL; overrides the choice above.")
    image_alt = forms.CharField(max_length=300)
    image_caption = forms.CharField(max_length=300, required=False)
    published = forms.DateField(input_formats=["%Y-%m-%d"], help_text="YYYY-MM-DD")
    sections = forms.CharField(max_length=100_000, widget=forms.Textarea(attrs={"rows": 24}), strip=False)

    def __init__(self, *args, new=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.new = new
        self.fields["image"].choices = [("", "(use the URL below)")] + image_choices()
        self.fields["slug"].required = new

    def clean_slug(self):
        slug = self.cleaned_data["slug"].strip().lower()
        if not self.new:
            return slug
        validate_slug(slug)
        if slug in ARTICLES or ContentOverride.objects.filter(key=f"blog:{slug}").exists():
            raise forms.ValidationError("A guide with this slug already exists.")
        return slug

    def clean_image_url(self):
        url = self.cleaned_data["image_url"].strip()
        if url:
            URLValidator(schemes=["https"])(url)
        return url

    def clean_sections(self):
        return parse_sections(self.cleaned_data["sections"], points=False)

    def clean(self):
        data = super().clean()
        if not self.errors and not (data.get("image_url") or data.get("image")):
            self.add_error("image", "Choose an image or give an https:// image URL.")
        return data

    def article_data(self) -> dict:
        data = self.cleaned_data
        return {
            "title": data["title"],
            "description": data["description"],
            "image": data["image_url"] or data["image"],
            "image_alt": data["image_alt"],
            "image_caption": data["image_caption"],
            "published": data["published"].isoformat(),
            "sections": data["sections"],
        }


def _article_initial(slug, article) -> dict:
    static_image = article.image if not article.image.startswith(("https://", "http://")) else ""
    return {
        "slug": slug,
        "title": article.title,
        "description": article.description,
        "image": static_image,
        "image_url": "" if static_image else article.image,
        "image_alt": article.image_alt,
        "image_caption": article.image_caption,
        "published": article.published,
        "sections": sections_to_text(article.sections, points=False),
    }


# ---- legal ---------------------------------------------------------------------

@control_required
def legal_list(request):
    edited = {row.key[6:]: row for row in ContentOverride.objects.filter(key__startswith="legal:")}
    pages = [
        {"key": key, "label": label, "override": edited.get(key), "public_url": reverse(key)}
        for key, label in LEGAL_PAGES.items()
    ]
    return render(request, "control/content/legal_list.html", {"pages": pages})


@stepup_required
def legal_edit(request, page_key):
    if page_key not in LEGAL_PAGES:
        raise Http404()
    key = f"legal:{page_key}"
    override = ContentOverride.objects.filter(key=key).first()
    current = _legal_page_context(page_key)
    preview = None
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "reset":
            if request.POST.get("confirm") != "yes":
                messages.error(request, "Tick the confirm box to reset this page.")
                return redirect("control:legal_edit", page_key=page_key)
            ContentOverride.objects.filter(key=key).delete()
            security.audit(request, "legal.reset", key)
            messages.success(request, f"{LEGAL_PAGES[page_key]} reset to the built-in text.")
            return redirect("control:legal_edit", page_key=page_key)
        form = LegalForm(request.POST)
        if form.is_valid():
            data = {field: form.cleaned_data[field] for field in LEGAL_FIELDS}
            if action == "preview":
                preview = data
            else:
                ContentOverride.objects.update_or_create(key=key, defaults={"data": data, "updated_by": request.control_email})
                security.audit(request, "legal.update", key, sections=len(data["sections"]))
                messages.success(request, f"{LEGAL_PAGES[page_key]} saved and live.")
                return redirect("control:legal_edit", page_key=page_key)
    else:
        initial = {field: current[field] for field in LEGAL_FIELDS}
        initial["sections"] = sections_to_text(current["sections"], points=True)
        form = LegalForm(initial=initial)
    return render(request, "control/content/legal_edit.html", {
        "form": form, "page_key": page_key, "label": LEGAL_PAGES[page_key], "override": override,
        "preview": preview, "public_url": reverse(page_key),
    })


# ---- blog ----------------------------------------------------------------------

@control_required
def blog_list(request):
    data = overrides("blog:")
    rows = [
        {
            "slug": slug,
            "article": article,
            "custom": slug not in ARTICLES,
            "edited": slug in ARTICLES and any(f in data.get(slug, {}) for f in BLOG_FIELDS),
            "hidden": bool(data.get(slug, {}).get("hidden")),
        }
        for slug, article in all_articles(include_hidden=True).items()
    ]
    return render(request, "control/content/blog_list.html", {"rows": rows})


@stepup_required
def blog_new(request):
    form = ArticleForm(request.POST or None, new=True, initial={"published": date.today().isoformat()})
    if request.method == "POST" and form.is_valid():
        slug = form.cleaned_data["slug"]
        data = {"custom": True, **form.article_data()}
        ContentOverride.objects.create(key=f"blog:{slug}", data=data, updated_by=request.control_email)
        security.audit(request, "blog.create", f"blog:{slug}")
        messages.success(request, "Guide published.")
        return redirect("control:blog_edit", slug=slug)
    return render(request, "control/content/blog_edit.html", {"form": form, "new": True})


@stepup_required
def blog_edit(request, slug):
    article = all_articles(include_hidden=True).get(slug)
    if article is None:
        raise Http404()
    key = f"blog:{slug}"
    if request.method == "POST":
        form = ArticleForm(request.POST)
        if form.is_valid():
            existing = overrides(key).get("", {})
            data = {k: existing[k] for k in ("custom", "hidden") if k in existing}
            data.update(form.article_data())
            ContentOverride.objects.update_or_create(key=key, defaults={"data": data, "updated_by": request.control_email})
            security.audit(request, "blog.update", key)
            messages.success(request, "Guide saved.")
            return redirect("control:blog_edit", slug=slug)
    else:
        form = ArticleForm(initial=_article_initial(slug, article))
    return render(request, "control/content/blog_edit.html", {
        "form": form, "slug": slug, "article": article, "article_image": image_url(article.image),
        "custom": slug not in ARTICLES, "hidden": bool(overrides(key).get("", {}).get("hidden")),
    })


@stepup_required
def blog_action(request, slug):
    if request.method != "POST":
        return redirect("control:blog")
    key = f"blog:{slug}"
    existing = overrides(key).get("", {})
    custom = slug not in ARTICLES
    if custom and not existing:
        raise Http404()
    action = request.POST.get("action")
    if action in ("hide", "unhide"):
        data = {**existing, "hidden": action == "hide"}
        ContentOverride.objects.update_or_create(key=key, defaults={"data": data, "updated_by": request.control_email})
    elif action in ("delete", "reset") and request.POST.get("confirm") == "yes":
        if action == "delete" and custom:
            ContentOverride.objects.filter(key=key).delete()
        elif action == "reset" and not custom:
            if existing.get("hidden"):  # reset restores the built-in text but keeps the guide hidden
                ContentOverride.objects.filter(key=key).update(data={"hidden": True}, updated_by=request.control_email)
            else:
                ContentOverride.objects.filter(key=key).delete()
        else:
            raise Http404()
    else:
        messages.error(request, "Tick the confirm box first.")
        return redirect("control:blog")
    security.audit(request, f"blog.{action}", key)
    messages.success(request, f"Guide '{slug}': {action} done.")
    return redirect("control:blog")


urlpatterns = [
    path("legal/", legal_list, name="legal"),
    path("legal/<slug:page_key>/", legal_edit, name="legal_edit"),
    path("blog/", blog_list, name="blog"),
    path("blog/new/", blog_new, name="blog_new"),
    path("blog/<slug:slug>/edit/", blog_edit, name="blog_edit"),
    path("blog/<slug:slug>/action/", blog_action, name="blog_action"),
]
