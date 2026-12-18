"""Celery entry point: ``celery -A clipflow.worker worker`` and ``celery -A clipflow.worker beat``."""

from clipflow import bots  # noqa: F401  (registers job handlers)
from clipflow.shared.database import init_db
from clipflow.shared.queue import celery_app, configure_celery

configure_celery()
init_db()
app = celery_app
