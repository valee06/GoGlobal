from uuid import uuid4

from django.contrib.sessions.models import Session
from django.db import transaction
from django.utils import timezone

from exchange.models import BuddyAssignment, PersonalTask
from reminders.models import Reminder, ReminderStatus

from .audit import record_domain_event
from .models import User


def _delete_student_sessions(student, code_ids):
    for session in Session.objects.iterator():
        data = session.get_decoded()
        reset_grant = data.get("password_reset_grant") or {}
        reset_email = data.get("pending_reset_email") or ""

        if (
            str(data.get("_auth_user_id")) == str(student.pk)
            or data.get("pending_verify_user_id") == student.pk
            or reset_email.casefold() == student.email.casefold()
            or reset_grant.get("code_id") in code_ids
        ):
            session.delete()


@transaction.atomic
def anonymize_student(student_id):
    """Очистить персональные данные, сохранив историю обмена."""
    student = User.objects.select_for_update().get(
        pk=student_id,
        role=User.Role.STUDENT,
    )
    if student.anonymized_at is not None:
        return False

    now = timezone.now()
    tasks = PersonalTask.objects.filter(participation__student=student)

    tasks.update(
        is_archived=True,
        submission_comment="",
        review_comment="",
    )
    BuddyAssignment.objects.filter(
        participation__student=student,
        ended_at__isnull=True,
    ).update(ended_at=now)
    Reminder.objects.filter(
        task__in=tasks,
        status=ReminderStatus.SCHEDULED,
    ).update(
        status=ReminderStatus.CANCELLED,
        reason_code="student_anonymized",
        updated_at=now,
    )

    code_ids = set(student.one_time_codes.values_list("pk", flat=True))
    _delete_student_sessions(student, code_ids)
    student.one_time_codes.all().delete()

    student.email = f"archived-{uuid4().hex}@example.invalid"
    student.full_name = ""
    student.first_name = ""
    student.last_name = ""
    student.notifications_enabled = False
    student.notifications_consented_at = None
    student.notifications_revoked_at = None
    student.notification_address = ""
    student.notification_channel = ""
    student.notification_timezone = ""
    student.last_login = None
    student.email_verified = False
    student.is_active = False
    student.is_approved = False
    student.set_unusable_password()
    student.anonymized_at = now
    student.save(update_fields=[
        "email", "full_name", "first_name", "last_name",
        "notifications_enabled", "notifications_consented_at", "notifications_revoked_at",
        "notification_address", "notification_channel",
        "notification_timezone", "last_login", "email_verified",
        "is_active", "is_approved", "password", "anonymized_at",
    ])

    record_domain_event(
        operation="privacy.cleanup_done",
        object_type="user",
        object_id=student.pk,
        result="success",
        reason_code="student_anonymized",
    )
    return True