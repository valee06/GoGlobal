"""Public recalculation interface. No email sending."""
import logging
from functools import partial

from django.conf import settings
from django.db import transaction

from exchange.models import PersonalTask

from .planning import recalculate_task


logger = logging.getLogger(__name__)


def _run_recalculation(task_id, clock):
    try:
        reminder = recalculate_task(
            task_id,
            channel_available=True,
            clock=clock,
        )
    except PersonalTask.DoesNotExist:
        logger.info(
            "event=reminder.task_missing task_id=%s",
            task_id,
        )
    except Exception as exc:
        # Не выводим текст исключения: там могут быть личные данные.
        logger.error(
            "event=reminder.recalculation_failed "
            "task_id=%s error_type=%s",
            task_id,
            type(exc).__name__,
        )
    else:
        logger.info(
            "event=reminder.recalculation_completed "
            "task_id=%s reminder_id=%s",
            task_id,
            reminder.pk if reminder is not None else None,
        )


def recalculate_reminders(task_id, *, clock=None):
    if not getattr(
        settings,
        "REMINDERS_PLANNING_ENABLED",
        False,
    ):
        return

    transaction.on_commit(
        partial(_run_recalculation, task_id, clock)
    )