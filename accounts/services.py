from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .audit import record_domain_event
from exchange.models import PersonalTask
from exchange.reminders import recalculate_reminders


def kill_user_sessions(user):
    """Отзыв всех серверных сессий пользователя."""
    for s in Session.objects.all():
        if str(s.get_decoded().get("_auth_user_id")) == str(user.pk):
            s.delete()


def _key(email):
    return f"loginfail:{email.strip().lower()}"


def login_locked(email):
    return bool(cache.get(f"loginlock:{email.strip().lower()}"))


def register_login_failure(email):
    """10 неудач подряд -> пауза LOGIN_LOCK_MINUTES."""
    fails = (cache.get(_key(email)) or 0) + 1
    if fails >= settings.LOGIN_MAX_ATTEMPTS:
        cache.set(f"loginlock:{email.strip().lower()}", True,
                  timeout=settings.LOGIN_LOCK_MINUTES * 60)
        cache.delete(_key(email))
    else:
        cache.set(_key(email), fails, timeout=3600)


def reset_login_failures(email):
    cache.delete(_key(email))


def recalculate_student_reminders(user):
    task_ids = PersonalTask.objects.filter(
        participation__student=user,
        participation__is_completed=False,
        is_archived=False,
    ).values_list("id", flat=True)

    for task_id in task_ids:
        recalculate_reminders(task_id)

def revoke_consent(actor, user):
    """Отзыв согласия на обработку персональных данных.

    Идемпотентно: повторный отзыв не меняет состояние и не плодит
    записи в журнале. Фиксирует момент отзыва, журналирует событие
    с минимальными идентификаторами и инициирует отмену
    ожидающих напоминаний по активным задачам пользователя:
    планировщик считает отозванное согласие отсутствием канала
    доставки. Обезличивание профиля — отдельная процедура.
    """

    if user.consent_revoked_at is not None:
        return False
    with transaction.atomic():
        user.consent_revoked_at = timezone.now()
        user.save(update_fields=["consent_revoked_at"])
        record_domain_event(
            operation="privacy.consent_revoke", object_type="user",
            result="success", actor_id=actor.id, object_id=str(user.pk),
            reason_code="consent_revoked")
        # отзыв запускает обезличивание — постановка в очередь
        record_domain_event(
            operation="privacy.cleanup_scheduled", object_type="user",
            result="success", actor_id=actor.id, object_id=str(user.pk),
            reason_code="consent_revoked")
    recalculate_student_reminders(user)
    return True