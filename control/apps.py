from django.apps import AppConfig


class ControlConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "control"
    verbose_name = "Owner control panel"

    def ready(self):
        from . import signals  # noqa: F401
