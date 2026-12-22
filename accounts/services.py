from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .audit import record_domain_event
from .email_utils import normalize_email_address
from .models import User
from exchange.models import PersonalTask
from exchange.reminders import recalculate_reminders


def kill_user_sessions(user):
    """Отзыв всех серверных сессий пользователя."""
    for s in Session.objects.all():
        if str(s.get_decoded().get("_auth_user_id")) == str(user.pk):
            s.delete()


def _login_failure_key(email):
    return f"loginfail:{normalize_email_address(email)}"


def _login_lock_key(email):
    return f"loginlock:{normalize_email_address(email)}"


def login_locked(email):
    return bool(cache.get(_login_lock_key(email)))


def register_login_failure(email):
    """10 неудач подряд -> пауза LOGIN_LOCK_MINUTES."""
    failure_key = _login_failure_key(email)
    fails = (cache.get(failure_key) or 0) + 1

    if fails >= settings.LOGIN_MAX_ATTEMPTS:
        cache.set(
            _login_lock_key(email),
            True,
            timeout=settings.LOGIN_LOCK_MINUTES * 60,
        )
        cache.delete(failure_key)
    else:
        cache.set(failure_key, fails, timeout=3600)


def reset_login_failures(email):
    cache.delete(_login_failure_key(email))


def recalculate_student_reminders(user):
    task_ids = PersonalTask.objects.filter(
        participation__student=user,
        participation__is_completed=False,
        is_archived=False,
    ).values_list("id", flat=True)

    for task_id in task_ids:
        recalculate_reminders(task_id)

def revoke_consent(actor, user):
    """Зафиксировать отзыв согласия и поставить очистку в очередь."""
    with transaction.atomic():
        revoked_at = timezone.now()
        updated = User.objects.filter(
            pk=user.pk,
            consent_revoked_at__isnull=True,
            anonymized_at__isnull=True,
        ).update(consent_revoked_at=revoked_at)

        if not updated:
            return False

        record_domain_event(
            operation="privacy.consent_revoke",
            object_type="user",
            result="success",
            actor_id=actor.id,
            object_id=str(user.pk),
            reason_code="consent_revoked",
        )
        record_domain_event(
            operation="privacy.cleanup_scheduled",
            object_type="user",
            result="success",
            actor_id=actor.id,
            object_id=str(user.pk),
            reason_code="consent_revoked",
        )

    user.consent_revoked_at = revoked_at
    recalculate_student_reminders(user)
    return True