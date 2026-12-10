"""Owner-editable page text.

    {% load sitetext %}
    {% sitetext "landing.hero.title" %}Default text{% endsitetext %}
    <img alt="{% sitetext_value "landing.hero.image_alt" "Default alt" %}">
    {% seo_meta "title" as seo_title %}   (per-route title/description from accounts.seo)

An override is ContentOverride(key="text:<key>").data["value"]. It is plain text: always HTML-escaped,
line breaks become <br>, and {name} / {plans.monthly.price_label} placeholders that the default text uses are filled
from the template context (escaped too). No HTML is ever allowed, so an override cannot inject markup or script.
All overrides are loaded with one query, cached until a panel edit calls invalidate().
"""

import logging
import re

from django import template
from django.core.cache import cache
from django.template.base import VariableNode
from django.utils.html import escape
from django.utils.safestring import mark_safe

register = template.Library()
logger = logging.getLogger("control")

CACHE_KEY = "sitetext:overrides:v1"
PLACEHOLDER = re.compile(r"\{([A-Za-z_][\w.]*)\}")


def load_overrides() -> dict:
    try:
        data = cache.get(CACHE_KEY)
        if data is None:
            from control.models import ContentOverride

            data = {
                row.key[5:]: str((row.data or {}).get("value", ""))
                for row in ContentOverride.objects.filter(key__startswith="text:")
                if (row.data or {}).get("value", "") != ""
            }
            cache.set(CACHE_KEY, data, None)
        return data
    except Exception:  # noqa: BLE001 - fail open: the public pages show their default text
        logger.warning("sitetext overrides unavailable; using default text", exc_info=True)
        return {}


def invalidate() -> None:
    cache.delete(CACHE_KEY)


def _overrides(context) -> dict:
    # One cache read per request (memo on the request), one DB query per edit.
    request = context.get("request")
    memo = getattr(request, "_sitetext", None)
    if memo is None:
        memo = load_overrides()
        if request is not None:
            request._sitetext = memo
    return memo


def render_override(value: str, context, allowed=frozenset()) -> str:
    # Only variables the default text itself uses may be filled in (no reaching into request.user etc.).
    def fill(match):
        if match.group(1) not in allowed:
            return match.group(0)
        try:
            return escape(template.Variable(match.group(1)).resolve(context))
        except template.VariableDoesNotExist:
            return match.group(0)

    html = PLACEHOLDER.sub(fill, escape(value))
    return mark_safe(html.replace("\r\n", "\n").replace("\n", "<br>"))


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
    return render_override(value, context)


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

