"""Public reminder planning, reservation, and delivery services."""

import logging
from datetime import timedelta
from functools import partial
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.core.validators import validate_email
from django.db import connection, models, transaction
from django.utils import timezone

from exchange.timezones import task_zoneinfo
from exchange.models import PersonalTask, TaskStatus
from exchange.services import lock_personal_task

from .clocks import SystemClock
from .models import Reminder, ReminderStatus
from .outcomes import DeliveryOutcome, DeliveryResult
from .planning import recalculate_task, task_is_eligible
from .scheduling import as_utc


logger = logging.getLogger(__name__)


def _run_recalculation(task_id, clock):
    try:
        reminder = recalculate_task(
            task_id,
            channel_available=True,
            clock=clock,
        )
    except PersonalTask.DoesNotExist:
        logger.info("event=reminder.task_missing task_id=%s", task_id)
    except Exception as exc:
        # Текст исключения может содержать личные данные.
        logger.error(
            "event=reminder.recalculation_failed task_id=%s error_type=%s",
            task_id,
            type(exc).__name__,
        )
    else:
        logger.info(
            "event=reminder.recalculation_completed task_id=%s reminder_id=%s",
            task_id,
            reminder.pk if reminder is not None else None,
        )


def recalculate_reminders(task_id, *, clock=None):
    if not getattr(settings, "REMINDERS_PLANNING_ENABLED", False):
        return

    transaction.on_commit(partial(_run_recalculation, task_id, clock))


def reminder_email_recipient(student):
    if student.notification_channel != student.NotificationChannel.EMAIL:
        return None

    address = student.notification_address.strip() or student.email.strip()
    try:
        validate_email(address)
    except ValidationError:
        return None
    return address


def reserve_due_reminder(reminder_id, *, channel_available, clock=None):
    """Reserve one due reminder and return its attempt UUID."""
    if not isinstance(channel_available, bool):
        raise ValueError("channel_available_must_be_boolean")

    now = as_utc((clock or SystemClock()).now())

    with transaction.atomic(durable=True):
        task_id = (
            Reminder.objects.filter(pk=reminder_id)
            .values_list("task_id", flat=True)
            .first()
        )
        if task_id is None:
            return None

        try:
            task = lock_personal_task(task_id)
        except PersonalTask.DoesNotExist:
            return None

        reminder = (
            Reminder.objects.select_for_update()
            .filter(
                pk=reminder_id,
                task_id=task_id,
                status=ReminderStatus.SCHEDULED,
                is_archived=False,
                scheduled_at__lte=now,
                attempt_id__isnull=True,
            )
            .first()
        )
        if reminder is None:
            return None

        if not task_is_eligible(task, channel_available=channel_available):
            return None
        if reminder_email_recipient(task.participation.student) is None:
            return None
        if task.status not in (TaskStatus.PENDING, TaskStatus.NEEDS_REVISION):
            return None

        deadline = as_utc(task.due_at)
        if reminder.source_due_at != deadline:
            return None

        siblings = Reminder.objects.filter(task_id=task_id).exclude(pk=reminder.pk)
        if siblings.filter(status=ReminderStatus.PROCESSING).exists():
            return None

        if siblings.filter(
            models.Q(source_due_at=deadline) | models.Q(source_due_at__isnull=True),
            status__in=(
                ReminderStatus.SENT,
                ReminderStatus.FAILED,
                ReminderStatus.DELIVERY_UNKNOWN,
            ),
        ).exists():
            return None

        reminder.status = ReminderStatus.PROCESSING
        reminder.attempt_id = uuid4()
        reminder.reserved_until = now + timedelta(minutes=5)
        reminder.reason_code = ""
        reminder.save(update_fields=[
            "status",
            "attempt_id",
            "reserved_until",
            "reason_code",
            "updated_at",
        ])
        return reminder.attempt_id


def finish_reminder_attempt(reminder_id, *, attempt_id, result, clock=None):
    """Record the result of the matching processing attempt."""
    if attempt_id is None:
        raise ValueError("attempt_id_required")
    if not isinstance(result, DeliveryResult):
        raise TypeError("delivery_result_required")

    now = as_utc((clock or SystemClock()).now())
    updated = Reminder.objects.filter(
        pk=reminder_id,
        status=ReminderStatus.PROCESSING,
        attempt_id=attempt_id,
    ).update(
        status=result.outcome.value,
        reason_code=result.reason_code,
        sent_at=now if result.outcome == DeliveryOutcome.SENT else None,
        reserved_until=None,
        updated_at=now,
    )
    return updated == 1


def send_due_reminder(reminder_id, *, clock=None):
    """Process one due email reminder and report whether its result was recorded."""
    if connection.in_atomic_block or not connection.get_autocommit():
        raise RuntimeError("reminder_delivery_requires_autocommit")

    attempt_id = reserve_due_reminder(
        reminder_id, channel_available=True, clock=clock
    )
    if attempt_id is None:
        return False

    reminder = (
        Reminder.objects.select_related(
            "task__item",
            "task__participation__student",
            "task__participation__route",
        )
        .filter(
            pk=reminder_id,
            status=ReminderStatus.PROCESSING,
            attempt_id=attempt_id,
            is_archived=False,
        )
        .first()
    )
    if reminder is None:
        return False

    task = reminder.task
    recipient = reminder_email_recipient(task.participation.student)

    # Между резервированием и отправкой задача или профиль могли измениться.
    if (
        not task_is_eligible(task, channel_available=recipient is not None)
        or task.status not in (TaskStatus.PENDING, TaskStatus.NEEDS_REVISION)
        or reminder.source_due_at != task.due_at
    ):
        result = DeliveryResult(DeliveryOutcome.FAILED, "no_longer_eligible")
    else:
        try:
            now = (clock or SystemClock()).now()
            zone = task_zoneinfo(task)
            deadline = timezone.localtime(task.due_at, zone)
            deadline_text = deadline.strftime("%d.%m.%Y в %H:%M")

            remaining_seconds = (task.due_at - now).total_seconds()

            if remaining_seconds <= 0:
                remaining_text = "Срок сдачи уже истёк."
            else:
                # Округляем вверх, чтобы до наступления срока
                # не показывать «осталось 0 минут».
                total_minutes = int(
                    (remaining_seconds + 59) // 60
                )
                hours, minutes = divmod(total_minutes, 60)

                if total_minutes == 1440:
                    remaining_text = "До окончания срока остались 1 сутки."
                else:
                    remaining_text = (
                        "До окончания срока осталось: "
                        f"{hours} ч {minutes} мин."
                    )

            task_url = (
                f"{settings.SITE_URL.rstrip('/')}"
                f"/exchange/tasks/{task.pk}/"
            )

            accepted = send_mail(
                subject=f"GoGlobal: скоро срок сдачи — {task.item.title}",
                message=(
                    f"Срок сдачи задачи «{task.item.title}» "
                    f"заканчивается {deadline_text} ({zone.key}).\n\n"
                    f"{remaining_text}\n\n"
                    f"Открыть задачу: {task_url}\n"
                ),
                from_email=None,
                recipient_list=[recipient],
                fail_silently=False,
            )
        except Exception:
            # При сбое письмо могло быть принято. Повторять отправку нельзя.
            result = DeliveryResult(
                DeliveryOutcome.DELIVERY_UNKNOWN, "mail_backend_error"
            )
        else:
            result = (
                DeliveryResult(DeliveryOutcome.SENT)
                if accepted == 1
                else DeliveryResult(DeliveryOutcome.FAILED, "mail_not_accepted")
            )

    return finish_reminder_attempt(
        reminder_id, attempt_id=attempt_id, result=result, clock=clock
    )