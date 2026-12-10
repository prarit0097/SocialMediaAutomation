"""Owner-editable page text.

    {% load sitetext %}
    {% sitetext "landing.hero.title" %}Default text{% endsitetext %}
    <img alt="{% sitetext_value "landing.hero.image_alt" "Default alt" %}">
    {% seo_meta "title" as seo_title %}   (per-route title/description from accounts.seo)

An override is ContentOverride(key="text:<key>").data["value"]. It is plain text: always HTML-escaped,
line breaks become <br>, and {name} / {plans.monthly.price_label} placeholders that the default text uses are filled
from the template context (escaped too). No HTML is ever allowed, so an override cannot inject markup or script.
All overrides are loaded with one query and cached for CACHE_SECONDS under a versioned key; a panel edit calls
invalidate(), which bumps the version so no request can re-pin a snapshot read before the edit.
Attribute values (sitetext_value) get spaces instead of <br>.
"""

import logging
import re
import secrets

from django import template
from django.core.cache import cache
from django.template.base import VariableNode
from django.utils.html import escape
from django.utils.safestring import mark_safe

register = template.Library()
logger = logging.getLogger("control")

VERSION_KEY = "sitetext:overrides:version"
CACHE_SECONDS = 300
PLACEHOLDER = re.compile(r"\{([A-Za-z_][\w.]*)\}")


def _data_key() -> str:
    version = cache.get(VERSION_KEY)
    if version is None:
        cache.add(VERSION_KEY, secrets.token_hex(8), None)
        version = cache.get(VERSION_KEY)
    return f"sitetext:overrides:{version}"


def load_overrides() -> dict:
    key = data = None
    try:
        key = _data_key()
        data = cache.get(key)
    except Exception:  # noqa: BLE001 - cache down: fall through to the database
        logger.warning("sitetext cache unavailable; reading overrides from the database", exc_info=True)
    if data is not None:
        return data
    try:
        from control.models import ContentOverride

        data = {
            row.key[5:]: str((row.data or {}).get("value", ""))
            for row in ContentOverride.objects.filter(key__startswith="text:")
            if (row.data or {}).get("value", "") != ""
        }
    except Exception:  # noqa: BLE001 - fail open: the public pages show their default text
        logger.warning("sitetext overrides unavailable; using default text", exc_info=True)
        return {}
    if key is not None:
        try:
            cache.set(key, data, CACHE_SECONDS)
        except Exception:  # noqa: BLE001
            pass
    return data


def invalidate() -> None:
    try:
        cache.set(VERSION_KEY, secrets.token_hex(8), None)
    except Exception:  # noqa: BLE001 - the old snapshot still expires within CACHE_SECONDS
        logger.warning("sitetext cache version bump failed", exc_info=True)


def _overrides(context) -> dict:
    # One cache read per request (memo on the request), one DB query per edit.
    request = context.get("request")
    memo = getattr(request, "_sitetext", None)
    if memo is None:
        memo = load_overrides()
        if request is not None:
            request._sitetext = memo
    return memo


def render_override(value: str, context, allowed=frozenset(), attribute=False) -> str:
    # Only variables the default text itself uses may be filled in (no reaching into request.user etc.).
    def fill(match):
        if match.group(1) not in allowed:
            return match.group(0)
        try:
            return escape(template.Variable(match.group(1)).resolve(context))
        except template.VariableDoesNotExist:
            return match.group(0)

    html = PLACEHOLDER.sub(fill, escape(value))
    return mark_safe(html.replace("\r\n", "\n").replace("\n", " " if attribute else "<br>"))


@register.tag(name="sitetext")
def do_sitetext(parser, token):
    bits = token.split_contents()
    if len(bits) != 2 or bits[1][0] not in "\"'":
        raise template.TemplateSyntaxError("sitetext takes one quoted key")
    nodelist = parser.parse(("endsitetext",))
    parser.delete_first_token()
    return SiteTextNode(bits[1][1:-1], nodelist)


class SiteTextNode(template.Node):
    def __init__(self, key, nodelist):
        self.key = key
        self.nodelist = nodelist
        self.placeholders = frozenset(
            n.filter_expression.var.var
            for n in nodelist.get_nodes_by_type(VariableNode)
            if isinstance(n.filter_expression.var, template.Variable)
        )

    def render(self, context):
        value = _overrides(context).get(self.key)
        if value is None:
            return self.nodelist.render(context)
        return render_override(value, context, self.placeholders)


@register.simple_tag(takes_context=True)
def sitetext_value(context, key, default=""):
    """For attributes (alt, aria-label, ...): the override or the default, escaped."""
    value = _overrides(context).get(key)
    if value is None:
        return default  # simple_tag escapes it
    return render_override(value, context, attribute=True)


@register.simple_tag(takes_context=True)
def seo_meta(context, field):
    """Page <title>/meta description: 'text:seo.<route>.<field>' override, else accounts.seo's value."""
    page = context.get("seo_page")
    default = getattr(page, field, "") if page else ""
    request = context.get("request")
    match = getattr(request, "resolver_match", None)
    from accounts.seo import PUBLIC_PAGES

    if not match or match.view_name not in PUBLIC_PAGES:
        return default  # blog articles etc. keep their own metadata
    value = _overrides(context).get(f"seo.{match.view_name}.{field}")
    return default if value is None else value  # plain text; autoescaped where it is printed

