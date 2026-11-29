from django.db import transaction
from django.utils import timezone

from accounts.audit import record_domain_event
from accounts.emails import MailResult, send_deadline_changed
from accounts.models import User
from .models import (
    BuddyAssignment, ExchangeParticipation, PersonalTask, Stage, TaskStatus,
)
from .permissions import (can_assign_item, can_edit_participation,
                          can_view_participation, is_active_buddy,
                          is_responsible_for_task)


class PermissionDenied_(Exception):
    pass


def advance_stage(user, participation):
    """Перевод этапа 1→2→3, только вперёд."""
    if not can_edit_participation(user, participation):
        raise PermissionDenied_("Нет права менять это участие")
    if participation.current_stage >= Stage.RETURN:
        raise ValueError("Участие уже на последнем этапе")
    with transaction.atomic():
        participation.current_stage += 1
        participation.save(update_fields=["current_stage"])
        # TODO (карточка задач): заархивировать задачи прежнего этапа (FR-33)
    return participation


def complete_exchange(user, participation):
    """Завершение обмена. обезличивание — отдельная карточка."""
    if not can_edit_participation(user, participation):
        raise PermissionDenied_("Нет права завершать это участие")
    with transaction.atomic():
        participation.is_completed = True
        participation.completed_at = timezone.now()
        participation.save(update_fields=["is_completed", "completed_at"])
        active = participation.buddy_assignments.filter(ended_at__isnull=True)
        active.update(ended_at=timezone.now())  # назначение buddy закрывается
    return participation


def assign_buddy(user, participation, buddy):
    """единственный легальный путь назначить buddy.

    Прямое назначение через форму участия запрещено — только здесь.
    """
    if not can_edit_participation(user, participation):
        raise PermissionDenied_("Только закреплённый куратор назначает buddy")
    if not is_active_buddy(buddy):
        raise ValueError("Buddy должен быть одобренным активным пользователем с ролью buddy")
    with transaction.atomic():
        now = timezone.now()
        participation.buddy_assignments.filter(ended_at__isnull=True).update(ended_at=now)
        return BuddyAssignment.objects.create(
            participation=participation, buddy=buddy,
            assigned_by=user, assigned_at=now,
        )


def end_assignment(user, assignment):
    """завершение назначения с сохранением истории."""
    if not can_edit_participation(user, assignment.participation):
        raise PermissionDenied_("Нет права завершать это назначение")
    assignment.ended_at = timezone.now()
    assignment.save(update_fields=["ended_at"])
    return assignment


# Персональные задачи

def assign_task(user, participation, item, due_at=None):
    """Назначить студенту задачу по пункту чек-листа его маршрута.

    Повторный запрос с тем же пунктом вернёт
    существующую задачу, не создавая дубликат.
    Возвращает (task, created).
    """
    if item.route_id != participation.route_id:
        raise ValueError("Пункт не принадлежит маршруту участия")
    if not can_assign_item(user, participation, item):
        raise PermissionDenied_(
            "Назначать задачи этого этапа может только ответственный за этап "
            "(куратор — preparation/return, действующий buddy — stay)")
    if due_at is not None and due_at <= timezone.now():
        raise ValueError("Срок задачи должен быть в будущем")
    with transaction.atomic():
        # блокируем участие: конкурентная смена этапа/завершение не пройдёт
        # между проверками и сохранением
        participation = (ExchangeParticipation.objects
                         .select_for_update().get(pk=participation.pk))
        task = PersonalTask.objects.filter(
            participation=participation, item=item).first()
        if task is not None and not task.is_archived:
            return task, False  # идемпотентность: повтор ничего не меняет
        if task is None:
            task = PersonalTask.objects.create(
                participation=participation, item=item,
                assigned_by=user, due_at=due_at)
        else:
            # реактивация: задача была заархивирована (смена маршрута/этапа)
            # возвращаем её как новую: pending, чистые поля подачи/проверки
            task.is_archived = False
            task.status = TaskStatus.PENDING
            task.assigned_by = user
            task.due_at = due_at
            task.submission_comment = ""
            task.submitted_at = None
            task.reviewed_by = None
            task.reviewed_at = None
            task.review_comment = ""
            task.save()
        # контракт для планировщика напоминаний
        record_domain_event(
            operation="task.assign", object_type="task",
            result="success", actor_id=user.id, object_id=task.pk,
        )
    return task, True


def set_task_deadline(user, task, due_at):
    """Изменить срок персональной задачи.

    Меняет только ответственный за этап задачи. Статус и поля решения
    сохраняются (обновляется только due_at). После сохранения студенту
    уходит уведомление с уже новым сроком; ошибка отправки не откатывает
    срок, а фиксируется в аудите результатом error.
    """
    if not is_responsible_for_task(user, task):
        raise PermissionDenied_(
            "Срок меняет только ответственный за этап задачи "
            "(куратор — preparation/return, действующий buddy — stay)")
    if due_at is not None and due_at <= timezone.now():
        raise ValueError("Срок задачи должен быть в будущем")
    with transaction.atomic():
        task.due_at = due_at
        task.save(update_fields=["due_at", "updated_at"])
        # контракт для планировщика напоминаний: пересчитать отправки задачи
        record_domain_event(
            operation="deadline.change", object_type="task",
            result="success", actor_id=user.id, object_id=task.pk,
        )
    # уведомление — строго после сохранения; сбой почты не откатывает срок, а отражается в аудите
    try:
        result = send_deadline_changed(task)
    except Exception:
        result = None
    if result is not MailResult.ACCEPTED:
        record_domain_event(
            operation="deadline.change", object_type="task",
            result="error", actor_id=user.id, object_id=task.pk,
            reason_code="mail_rejected" if result is MailResult.REJECTED
                        else "mail_unknown",
        )
    return task


def tasks_for_participation(user, participation):
    """Задачи участия, видимые пользователю: студент и buddy —
    только текущий этап; куратор — все этапы своих студентов."""
    if not can_view_participation(user, participation):
        raise PermissionDenied_("Нет права видеть задачи этого участия")
    qs = participation.tasks.filter(is_archived=False).select_related("item")
    if user.role in (User.Role.STUDENT, User.Role.BUDDY):
        qs = qs.filter(item__stage=participation.current_stage)
    return qs


def change_route(user, participation, new_route):
    """Смена маршрута участия.

    Задачи привязаны к пунктам чек-листа КОНКРЕТНОГО маршрута, поэтому
    при смене маршрута все неархивные задачи прежнего маршрута
    архивируются: из списков они исчезают, история и статистика
    сохраняются, напоминания по ним больше не планируются.
    """
    if not can_edit_participation(user, participation):
        raise PermissionDenied_("Только закреплённый куратор меняет маршрут участия")
    if new_route.is_archived:
        raise ValueError("Маршрут в архиве")
    with transaction.atomic():
        # перечитываем из БД: вызывающий мог уже изменить объект в памяти,
        # а нам нужно настоящее прежнее состояние
        participation = (ExchangeParticipation.objects
                         .select_for_update().get(pk=participation.pk))
        if new_route.pk == participation.route_id:
            return participation
        participation.route = new_route
        participation.save(update_fields=["route"])
        # у задач этого участия пункты всегда прежнего маршрута —
        # архивируем всё, что не относится к новому
        participation.tasks.filter(is_archived=False).exclude(
            item__route=new_route).update(
                is_archived=True, updated_at=timezone.now())
    return participation