"""Почтовые уведомления об изменениях в обмене."""

import logging

from django.conf import settings
from django.utils import timezone

from accounts.emails import MailResult, send_email
from accounts.models import User

from .models import (BuddyAssignment, ExchangeParticipation, PersonalTask,
                     Stage, TaskStatus)
from .permissions import is_active_buddy, is_responsible_for_task
from .timezones import task_zoneinfo


logger = logging.getLogger(__name__)


def send_task_assigned(task_id):
    """Сообщить студенту о назначенной задаче."""
    try:
        task = (
            PersonalTask.objects
            .select_related(
                "item",
                "participation__student",
                "participation__route",
            )
            .get(pk=task_id)
        )
        student = task.participation.student

        if (
            task.is_archived
            or task.participation.is_completed
            or task.item.is_archived
            or task.item.route_id != task.participation.route_id
            or task.item.stage != task.participation.current_stage
            or not student.can_receive_notifications
            or not student.is_active
            or not student.is_approved
            or not student.email_verified
            or student.consent_revoked_at is not None
            or student.anonymized_at is not None
            or student.notification_channel
            != User.NotificationChannel.EMAIL
        ):
            return

        address = (
            student.notification_address.strip()
            or student.email.strip()
        )
        if not address:
            return

        if task.due_at is not None:
            zone = task_zoneinfo(task)
            deadline = timezone.localtime(task.due_at, zone)
            deadline_text = (
                f"{deadline:%d.%m.%Y в %H:%M} ({zone.key})"
            )
        else:
            deadline_text = "не установлен"

        url = (
            f"{settings.SITE_URL.rstrip('/')}"
            f"/exchange/tasks/{task.pk}/"
        )

        result = send_email(
            address,
            "GoGlobal: вам назначена задача",
            (
                f"Вам назначена задача «{task.item.title}».\n\n"
                f"Срок сдачи: {deadline_text}.\n\n"
                f"Открыть задачу: {url}\n"
            ),
        )

        if result is not MailResult.ACCEPTED:
            logger.warning(
                "event=task_assigned.email_failed task_id=%s result=%s",
                task_id,
                result.value,
            )
    except PersonalTask.DoesNotExist:
        return
    except Exception as exc:
        logger.error(
            "event=task_assigned.email_error task_id=%s error_type=%s",
            task_id,
            type(exc).__name__,
        )


def send_task_submitted(task_id, submitted_at):
    """Сообщить ответственному о задаче на проверке."""
    try:
        task = (
            PersonalTask.objects
            .select_related(
                "item",
                "participation__student",
                "participation__curator",
            )
            .get(pk=task_id)
        )
        participation = task.participation
        student = participation.student

        if (
            task.is_archived
            or task.item.is_archived
            or participation.is_completed
            or task.item.route_id != participation.route_id
            or task.item.stage != participation.current_stage
            or task.status != TaskStatus.AWAITING_CONFIRMATION
            or task.submitted_at != submitted_at
            or not student.is_active
            or student.consent_revoked_at is not None
            or student.anonymized_at is not None
        ):
            return

        if task.item.stage == Stage.STAY:
            assignment = (
                participation.buddy_assignments
                .filter(ended_at__isnull=True)
                .select_related("buddy")
                .first()
            )
            recipient = assignment.buddy if assignment else None
        else:
            recipient = participation.curator

        if recipient is None:
            return

        if (
            not recipient.can_receive_notifications
            or not is_responsible_for_task(recipient, task)
            or not recipient.email_verified
            or recipient.consent_revoked_at is not None
            or recipient.anonymized_at is not None
        ):
            return

        address = recipient.notification_address.strip() or recipient.email.strip()
        if not address:
            return

        url = (
            f"{settings.SITE_URL.rstrip('/')}"
            f"/exchange/tasks/{task.pk}/"
        )

        if recipient.role == User.Role.BUDDY:
            # buddy — уведомления только на английском
            student_name = student.full_name.strip() or "Student"
            subject = "GoGlobal: a task is waiting for your review"
            message = (
                f"Student {student_name} submitted the task "
                f"\"{task.item.title}\" for review.\n\n"
                "Open the task card to see the result and either "
                "confirm completion or return it for revision.\n\n"
                f"Open the task: {url}\n"
            )
        else:
            student_name = student.full_name.strip() or "Студент"
            subject = "GoGlobal: задача ожидает вашей проверки"
            message = (
                f"Студент {student_name} отправил на проверку "
                f"задачу «{task.item.title}».\n\n"
                "Откройте карточку, чтобы посмотреть результат "
                "и подтвердить выполнение или вернуть задачу "
                "на доработку.\n\n"
                f"Открыть задачу: {url}\n"
            )

        result = send_email(address, subject, message)

        if result is not MailResult.ACCEPTED:
            logger.warning(
                "event=task_submitted.email_failed task_id=%s result=%s",
                task_id,
                result.value,
            )
    except PersonalTask.DoesNotExist:
        return
    except Exception as exc:
        logger.error(
            "event=task_submitted.email_error task_id=%s error_type=%s",
            task_id,
            type(exc).__name__,
        )


def send_task_reviewed(task_id, reviewed_at):
    """Сообщить студенту результат проверки задачи."""
    try:
        task = (
            PersonalTask.objects
            .select_related(
                "item",
                "participation__student",
                "participation__route",
            )
            .get(pk=task_id)
        )
        participation = task.participation
        student = participation.student

        if (
            task.is_archived
            or task.item.is_archived
            or participation.is_completed
            or task.item.route_id != participation.route_id
            or task.item.stage != participation.current_stage
            or task.reviewed_at != reviewed_at
            or task.status not in (
                TaskStatus.CONFIRMED,
                TaskStatus.NEEDS_REVISION,
            )
            or not student.can_receive_notifications
            or not student.is_active
            or not student.is_approved
            or not student.email_verified
            or student.consent_revoked_at is not None
            or student.anonymized_at is not None
            or student.notification_channel
            != User.NotificationChannel.EMAIL
        ):
            return

        address = (
            student.notification_address.strip()
            or student.email.strip()
        )
        if not address:
            return

        comment = (task.review_comment or "").strip()

        if task.status == TaskStatus.CONFIRMED:
            subject = "GoGlobal: выполнение задачи подтверждено"
            message = (
                f"Выполнение задачи «{task.item.title}» "
                "подтверждено.\n\n"
            )
            if comment:
                message += f"Комментарий проверяющего: {comment}\n\n"
        else:
            subject = "GoGlobal: задачу нужно доработать"
            message = (
                f"Задача «{task.item.title}» возвращена "
                "на доработку.\n\n"
                f"Причина: {comment}\n\n"
                "Внесите исправления и отправьте задачу "
                "на проверку повторно.\n\n"
            )

            if task.due_at is not None:
                zone = task_zoneinfo(task)
                deadline = timezone.localtime(task.due_at, zone)
                message += (
                    f"Срок сдачи: {deadline:%d.%m.%Y в %H:%M} "
                    f"({zone.key}).\n\n"
                )

        url = (
            f"{settings.SITE_URL.rstrip('/')}"
            f"/exchange/tasks/{task.pk}/"
        )
        message += f"Открыть задачу: {url}\n"

        result = send_email(address, subject, message)

        if result is not MailResult.ACCEPTED:
            logger.warning(
                "event=task_reviewed.email_failed task_id=%s result=%s",
                task_id,
                result.value,
            )
    except PersonalTask.DoesNotExist:
        return
    except Exception as exc:
        logger.error(
            "event=task_reviewed.email_error task_id=%s error_type=%s",
            task_id,
            type(exc).__name__,
        )


def send_participation_changed(
    participation_id, *, event, expected, previous=None
):
    """Сообщить студенту об изменении участия в обмене."""
    try:
        participation = (
            ExchangeParticipation.objects
            .select_related("student", "route")
            .get(pk=participation_id)
        )
        student = participation.student

        if (
            not student.can_receive_notifications
            or not student.is_active
            or not student.is_approved
            or not student.email_verified
            or student.consent_revoked_at is not None
            or student.anonymized_at is not None
            or student.notification_channel
            != User.NotificationChannel.EMAIL
        ):
            return

        address = (
            student.notification_address.strip()
            or student.email.strip()
        )
        if not address:
            return

        if event == "stage":
            if (
                participation.is_completed
                or participation.current_stage != expected
            ):
                return

            previous_label = Stage(previous).label
            current_label = Stage(expected).label

            subject = "GoGlobal: изменён этап вашего обмена"
            message = (
                "Этап вашего обмена изменён "
                f"с «{previous_label}» на «{current_label}».\n\n"
                "Проверьте актуальный список задач "
                "в личном кабинете.\n\n"
            )

        elif event == "route":
            if (
                participation.is_completed
                or participation.route_id != expected
            ):
                return

            subject = "GoGlobal: изменён маршрут вашего обмена"
            message = (
                "Маршрут вашего обмена изменён.\n\n"
                f"Прежний маршрут: {previous}.\n"
                f"Новый маршрут: {participation.route.name}.\n\n"
                "Проверьте актуальную информацию об обмене "
                "и список задач в личном кабинете.\n\n"
            )

        elif event == "completed":
            if (
                not participation.is_completed
                or participation.completed_at != expected
            ):
                return

            subject = "GoGlobal: ваш обмен завершён"
            message = (
                f"Ваш обмен по маршруту «{participation.route.name}» "
                "отмечен как завершённый.\n\n"
                "Задачи этого участия перенесены в архив. "
                "Напоминания о сроках этих задач больше "
                "отправляться не будут.\n\n"
            )

        else:
            raise ValueError("unknown_participation_event")

        url = f"{settings.SITE_URL.rstrip('/')}/dashboard/"
        message += f"Открыть личный кабинет: {url}\n"

        result = send_email(address, subject, message)

        if result is not MailResult.ACCEPTED:
            logger.warning(
                "event=participation.email_failed "
                "participation_id=%s kind=%s result=%s",
                participation_id,
                event,
                result.value,
            )
    except ExchangeParticipation.DoesNotExist:
        return
    except Exception as exc:
        logger.error(
            "event=participation.email_error "
            "participation_id=%s kind=%s error_type=%s",
            participation_id,
            event,
            type(exc).__name__,
        )

def send_buddy_assigned(assignment_id):
    """Сообщить buddy о назначении на участие студента.

    Единый язык уведомлений buddy — английский. Назначение, успевшее
    завершиться до отправки (быстрая замена), письма не создаёт:
    адресат всегда соответствует действующему назначению. Повторное
    назначение той же пары идемпотентно в сервисе и сюда не доходит,
    поэтому дублей писем нет.
    """
    try:
        assignment = (
            BuddyAssignment.objects
            .select_related(
                "buddy",
                "participation__student",
                "participation__route",
            )
            .get(pk=assignment_id)
        )
        if assignment.ended_at is not None:
            return

        participation = assignment.participation
        buddy = assignment.buddy
        student = participation.student

        if (
            participation.is_completed
            or not is_active_buddy(buddy)
            or not buddy.can_receive_notifications
        ):
            return

        address = (
            buddy.notification_address.strip()
            or buddy.email.strip()
        )
        if not address:
            return

        url = f"{settings.SITE_URL.rstrip('/')}/exchange/wards/"

        student_name = student.full_name.strip() or "Student"
        subject = "GoGlobal: you are assigned as a buddy"
        message = (
            f"You have been assigned as a buddy to student "
            f"{student_name} on the route \"{participation.route.name}\".\n\n"
            "Open your students list to see the tasks waiting "
            "for review and the help contacts.\n\n"
            f"Open my students: {url}\n"
        )

        result = send_email(address, subject, message)

        if result is not MailResult.ACCEPTED:
            logger.warning(
                "event=buddy_assigned.email_failed "
                "assignment_id=%s result=%s",
                assignment_id,
                result.value,
            )
    except BuddyAssignment.DoesNotExist:
        return
    except Exception as exc:
        logger.error(
            "event=buddy_assigned.email_error "
            "assignment_id=%s error_type=%s",
            assignment_id,
            type(exc).__name__,
        )
