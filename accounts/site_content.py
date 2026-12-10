"""Public legal pages and blog guides merged with owner control panel overrides.

Overrides live in control.models.ContentOverride under keys "legal:<page_key>" and "blog:<slug>".
Built-in content in code is always the fallback. All text is plain and autoescaped by templates.
"""

import logging
from dataclasses import replace

from django.templatetags.static import static
from django.utils import timezone

from .articles import ARTICLES, RELATED_GUIDES, Article

logger = logging.getLogger(__name__)

LEGAL_FIELDS = ("eyebrow", "last_updated", "title", "intro", "sections")
BLOG_FIELDS = ("title", "description", "image", "image_alt", "image_caption", "published", "sections")


def overrides(prefix: str) -> dict[str, dict]:
    """{suffix: data} for every ContentOverride whose key starts with prefix."""
    from control.models import ContentOverride

    try:
        rows = ContentOverride.objects.filter(key__startswith=prefix).values_list("key", "data")
        return {key[len(prefix):]: data for key, data in rows if isinstance(data, dict)}
    except Exception:  # noqa: BLE001 - a DB hiccup must never take the public pages down; serve built-ins
        logger.warning("content overrides unavailable for %s; using built-in content", prefix)
        return {}


def legal_override(page_key: str) -> dict:
    data = overrides(f"legal:{page_key}").get("", {})
    return {field: data[field] for field in LEGAL_FIELDS if field in data}


def _merge(slug: str, data: dict) -> Article | None:
    fields = {field: data[field] for field in BLOG_FIELDS if field in data}
    if "sections" in fields:
        fields["sections"] = tuple((str(h), str(b)) for h, b in fields["sections"])
    base = ARTICLES.get(slug)
    if base is not None:
        return replace(base, **fields)
    if data.get("custom") and {"title", "description", "image", "image_alt", "sections"} <= fields.keys():
        return Article(**fields)
    return None


def override_dates(prefix: str) -> dict[str, str]:
    """{suffix: "YYYY-MM-DD" of the last panel edit} for every ContentOverride whose key starts with prefix."""
    from control.models import ContentOverride

    try:
        rows = ContentOverride.objects.filter(key__startswith=prefix).values_list("key", "updated_at")
        return {key[len(prefix):]: timezone.localdate(updated).isoformat() for key, updated in rows}
    except Exception:  # noqa: BLE001 - same fail-open rule as overrides()
        logger.warning("content override dates unavailable for %s", prefix)
        return {}


def all_articles(include_hidden: bool = False, request=None) -> dict[str, Article]:
    """Built-in guides (in code order) then panel-created ones (oldest published first).

    Pass the request to reuse one query per request (a blog page and its SEO metadata both need this).
    """
    memo = getattr(request, "_all_articles", None) if request is not None else None
    if memo is None:
        memo = {}
        if request is not None:
            request._all_articles = memo
    if include_hidden not in memo:
        memo[include_hidden] = _load_articles(include_hidden)
    return memo[include_hidden]


def _load_articles(include_hidden: bool) -> dict[str, Article]:
    data = overrides("blog:")
    merged = {}
    for slug in list(ARTICLES) + sorted(set(data) - set(ARTICLES), key=lambda s: (str(data[s].get("published", "")), s)):
        entry = data.get(slug, {})
        if entry.get("hidden") and not include_hidden:
            continue
        article = _merge(slug, entry)
        if article is not None:
            merged[slug] = article
    return merged


def related_guides(slug: str, articles: dict[str, Article]) -> list[tuple[str, Article]]:
    return [(s, articles[s]) for s in RELATED_GUIDES.get(slug, ()) if s in articles]


def image_url(image: str) -> str:
    """Site-relative or absolute URL for an article image (a static path or an https URL)."""
    return image if image.startswith(("https://", "http://")) else static(image)
