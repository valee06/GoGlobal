"""Internal planning only. No sending or connection to domain hooks."""
from django.db import transaction

from exchange.models import PersonalTask, TaskStatus

from .clocks import SystemClock
from .models import Reminder, ReminderStatus
from .scheduling import as_utc, calculate_scheduled_at


def task_is_eligible(task, *, channel_available):
    participation = task.participation
    student = participation.student

    return (
        not task.is_archived
        and not task.item.is_archived
        and not participation.is_completed
        and not participation.route.is_archived
        and task.item.route_id == participation.route_id
        and task.item.stage == participation.current_stage
        and task.due_at is not None
        and channel_available
        and bool(student.email.strip())
        and student.is_active
        and student.is_approved
        and student.email_verified
        and student.consent_revoked_at is None
    )


def recalculate_task(task_id, *, channel_available, clock=None):
    if not isinstance(channel_available, bool):
        raise ValueError("channel_available_must_be_boolean")

    now = as_utc((clock or SystemClock()).now())

    with transaction.atomic():
        task = (
            PersonalTask.objects.select_for_update()
            .select_related("participation__student", "participation__route", "item")
            .get(pk=task_id)
        )

        rows = list(
            Reminder.objects.select_for_update()
            .filter(task_id=task_id)
            .order_by("created_at", "pk")
        )

        def cancel_scheduled(except_id=None):
            ids = [
                row.pk
                for row in rows
                if row.status == ReminderStatus.SCHEDULED
                and row.pk != except_id
            ]
            if ids:
                Reminder.objects.filter(pk__in=ids).update(
                    status=ReminderStatus.CANCELLED,
                    reason_code="schedule_recalculated",
                    updated_at=now,
                )

        if not task_is_eligible(task, channel_available=channel_available):
            cancel_scheduled()
            return None

        if task.status == TaskStatus.AWAITING_CONFIRMATION:
            # Сохраняем расписание на время проверки задачи.
            return None

        if task.status not in (TaskStatus.PENDING, TaskStatus.NEEDS_REVISION):
            cancel_scheduled()
            return None

        deadline = as_utc(task.due_at)

        # У зарезервированной записи уже мог начаться внешний вызов.
        if any(row.status == ReminderStatus.PROCESSING for row in rows):
            cancel_scheduled()
            return None

        terminal_states = {
            ReminderStatus.SENT,
            ReminderStatus.FAILED,
            ReminderStatus.DELIVERY_UNKNOWN,
        }

        # Старые записи без source_due_at тоже блокируют повторную попытку.
        if any(
            row.source_due_at in (None, deadline)
            and row.status in terminal_states
            for row in rows
        ):
            cancel_scheduled()
            return None

        current = next(
            (
                row
                for row in rows
                if row.source_due_at == deadline
                and row.status == ReminderStatus.SCHEDULED
                and not row.is_archived
            ),
            None,
        )

        if current:
            cancel_scheduled(except_id=current.pk)
            return current

        cancel_scheduled()
        scheduled = calculate_scheduled_at(deadline, now=now)

        row, created = Reminder.objects.get_or_create(
            task_id=task_id,
            scheduled_at=scheduled,
            defaults={"source_due_at": deadline},
        )

        if created:
            return row

        row.refresh_from_db()

        # Повторно используем отменённую запись только до первой попытки.
        if (
            row.status == ReminderStatus.CANCELLED
            and row.attempt_id is None
            and row.sent_at is None
            and not row.is_archived
        ):
            row.status = ReminderStatus.SCHEDULED
            row.source_due_at = deadline
            row.reason_code = ""
            row.updated_at = now
            row.save(update_fields=[
                "status",
                "source_due_at",
                "reason_code",
                "updated_at",
            ])
            return row

        return None