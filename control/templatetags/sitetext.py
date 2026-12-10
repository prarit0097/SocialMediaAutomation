"""{% sitetext "landing.hero_title" %}Default text{% endsitetext %} (OWNED BY: page-text agent)."""

from django import template

register = template.Library()


@register.tag(name="sitetext")
def do_sitetext(parser, token):
    bits = token.split_contents()
    if len(bits) != 2:
        raise template.TemplateSyntaxError("sitetext takes one quoted key")
    nodelist = parser.parse(("endsitetext",))
    parser.delete_first_token()
    return SiteTextNode(bits[1][1:-1], nodelist)


class SiteTextNode(template.Node):
    def __init__(self, key, nodelist):
        self.key = key
        self.nodelist = nodelist

    def render(self, context):
        return self.nodelist.render(context)
