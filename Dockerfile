FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

# All native deps ship as wheels (psycopg[binary], Pillow, gevent, cryptography),
# so no compiler or libpq headers are needed in the image.
RUN groupadd --system appuser \
    && useradd --system --gid appuser --create-home --home-dir /home/appuser appuser

COPY requirements.txt /app/
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=appuser:appuser . /app/
# /app itself must stay writable: celery beat writes celerybeat-schedule into the cwd.
RUN chown appuser:appuser /app \
    && install -d -o appuser -g appuser /app/staticfiles /app/media

USER appuser

CMD ["gunicorn", "social_automation.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "3"]
