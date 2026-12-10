"""Public-site controls (OWNED BY: pages agent): page on/off, maintenance mode, announcement banner."""


class SiteControlMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)


def site_context(request):
    return {}
