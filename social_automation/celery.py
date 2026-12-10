import os

from celery import Celery
from celery.signals import task_prerun

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "social_automation.settings")

app = Celery("social_automation")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()


@task_prerun.connect
def _refresh_runtime_settings(**_kwargs):
    # Pick up API keys / settings changed in the owner control panel without a worker restart.
    from control.runtime import refresh

    try:
        refresh()
    except Exception:  # noqa: BLE001 - a settings refresh must never fail a task
        pass
