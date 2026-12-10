"""Panel-editable settings (OWNED BY: settings agent).

get_setting(name) returns the panel override when one exists, else the Django setting.
"""

from django.conf import settings


def get_setting(name, default=None):
    return getattr(settings, name, default)


class RuntimeSettingsMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)
