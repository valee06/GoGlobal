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
from .reminders import recalculate_reminders

class PermissionDenied_(Exception):
    pass


def advance_stage(user, participation):
    """Перевод этапа 1→2→3, только вперёд."""
    if not can_edit_participation(user, participation):
        raise PermissionDenied_("Нет права менять это участие")
    if participation.current_stage >= Stage.RETURN:
        raise ValueError("Участие уже на последнем этапе")
    with transaction.atomic():
        previous_stage = participation.current_stage
        participation.current_stage += 1
        participation.save(update_fields=["current_stage"])
        # задачи прежнего этапа архивируются, но остаются в статистике своего этапа
        archived_ids = list(
            participation.tasks
            .filter(is_archived=False, item__stage=previous_stage)
            .values_list("id", flat=True))
        if archived_ids:
            PersonalTask.objects.filter(id__in=archived_ids).update(
                is_archived=True, updated_at=timezone.now())
    # напоминания архивных задач больше не нужны
    for task_id in archived_ids:
        recalculate_reminders(task_id)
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
    """единственный путь назначить buddy.

    Замена атомарна: прежнее назначение завершается и новое создаётся
    в одной транзакции — при сбое новой записи прежнее остаётся
    действующим. Повторное назначение того же buddy идемпотентно:
    действующее назначение этой пары не дублируется.
    Прямое назначение через форму участия запрещено — только здесь.
    """
    if not can_edit_participation(user, participation):
        raise PermissionDenied_("Только закреплённый куратор назначает buddy")
    if not is_active_buddy(buddy):
        raise ValueError("Buddy должен быть одобренным активным пользователем с ролью buddy")
    with transaction.atomic():
        # блокируем участие: параллельное назначение не создаст дубликат
        participation = (ExchangeParticipation.objects
                         .select_for_update().get(pk=participation.pk))
        if participation.is_completed:
            raise ValueError("Обмен завершён — назначение невозможно")
        active = participation.buddy_assignments.filter(
            ended_at__isnull=True).first()
        if active is not None and active.buddy_id == buddy.pk:
            return active  # повтор формы: действующее назначение не дублируем
        now = timezone.now()
        if active is not None:
            active.ended_at = now
            active.save(update_fields=["ended_at"])
        assignment = BuddyAssignment.objects.create(
            participation=participation, buddy=buddy,
            assigned_by=user, assigned_at=now,
        )
        record_domain_event(
            operation="buddy.assign", object_type="participation",
            result="success", actor_id=user.id, object_id=participation.pk,
        )
        return assignment
    

def end_assignment(user, assignment):
    """завершение назначения с сохранением истории.

    Права buddy прекращаются со следующего запроса (проверки прав
    читают назначения из базы). Повторное завершение безопасно.
    """
    if not can_edit_participation(user, assignment.participation):
        raise PermissionDenied_("Нет права завершать это назначение")
    if assignment.ended_at is not None:
        return assignment  # уже завершено — повтор ничего не меняет
    assignment.ended_at = timezone.now()
    assignment.save(update_fields=["ended_at"])
    record_domain_event(
        operation="buddy.end", object_type="participation",
        result="success", actor_id=user.id,
        object_id=assignment.participation_id,
    )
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
    # пересчёт после фиксации транзакции; сбой планировщика не откатывает назначение
    recalculate_reminders(task.pk)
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
    # расписание напоминаний зависит от срока — пересчитать;
    # сбой планировщика не откатывает срок
    recalculate_reminders(task.pk)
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
    if user.role == User.Role.STUDENT and not user.profile_complete:
        raise PermissionDenied_("Сначала заполните анкету в личном кабинете")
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


def submit_task(user, task, comment=""):
    """студент отмечает свою задачу выполненной
    (pending/needs_revision -> awaiting_confirmation).

    Подаётся только собственная неархивная задача текущего этапа.
    Повторная подача очищает прежнее решение проверяющего
    (reviewed_by, reviewed_at, review_comment). Просроченная подача
    допустима и не равна подтверждению.
    """
    if user.pk != task.participation.student_id:
        raise PermissionDenied_(
            "Отметить выполнение может только студент, "
            "которому назначена задача")
    if not user.profile_complete:
        raise PermissionDenied_("Сначала заполните анкету в личном кабинете")
    with transaction.atomic():
        task = (PersonalTask.objects.select_for_update()
                .select_related("item", "participation").get(pk=task.pk))
        participation = task.participation
        if (task.is_archived or participation.is_completed
                or task.item.stage != participation.current_stage):
            raise ValueError("Задача недоступна для подачи")
        if task.status not in (TaskStatus.PENDING, TaskStatus.NEEDS_REVISION):
            raise ValueError("Задача уже отправлена на проверку или подтверждена")
        task.status = TaskStatus.AWAITING_CONFIRMATION
        task.submission_comment = (comment or "").strip()
        task.submitted_at = timezone.now()
        # повторная подача: прежнее решение полностью очищается
        task.reviewed_by = None
        task.reviewed_at = None
        task.review_comment = ""
        task.save(update_fields=[
            "status", "submission_comment", "submitted_at",
            "reviewed_by", "reviewed_at", "review_comment", "updated_at"])
    return task


def review_task(user, task, approve, comment=""):
    """решение ответственного по задаче на проверке.

    approve=True -> confirmed; approve=False -> needs_revision, комментарий
    обязателен (непустой после удаления пробелов). Право проверяется один
    раз в единой точке, по актуальным данным внутри транзакции: куратор —
    для задач preparation/return, действующий buddy — для stay. Повторная
    команда не создаёт второе решение: статус уже не awaiting_confirmation.
    """
    comment = (comment or "").strip()
    if not approve and not comment:
        raise ValueError("Укажите причину возврата на доработку")
    with transaction.atomic():
        task = (PersonalTask.objects.select_for_update()
                .select_related("item", "participation").get(pk=task.pk))
        if not is_responsible_for_task(user, task):
            raise PermissionDenied_(
                "Проверить задачу может только ответственный за её этап "
                "(куратор — preparation/return, действующий buddy — stay)")
        if task.status != TaskStatus.AWAITING_CONFIRMATION:
            raise ValueError("Задача не ожидает проверки")
        task.status = (TaskStatus.CONFIRMED if approve
                       else TaskStatus.NEEDS_REVISION)
        task.reviewed_by = user
        task.reviewed_at = timezone.now()
        task.review_comment = comment
        task.save(update_fields=[
            "status", "reviewed_by", "reviewed_at", "review_comment",
            "updated_at"])
        record_domain_event(
            operation="task.check", object_type="task",
            result="success", actor_id=user.id, object_id=task.pk,
        )
    # подтверждение прекращает напоминания, возврат пересчитывает расписание;
    # сбой планировщика не откатывает решение
    recalculate_reminders(task.pk)
    return task


def stage_progress(participation):
    """прогресс по этапам — confirmed этапа / все задачи этапа x 100.

    Архивные задачи учитываются в статистике своего этапа. Отдельно
    считаются задачи на проверке и просроченные. Пустой этап даёт 0%
    без деления на ноль. Возвращает {stage: {...}} для всех этапов.
    """
    stats = {
        stage: {"total": 0, "confirmed": 0, "awaiting": 0,
                "overdue": 0, "percent": 0}
        for stage in Stage.values
    }
    now = timezone.now()
    for task in participation.tasks.select_related("item"):
        row = stats[task.item.stage]
        row["total"] += 1
        if task.status == TaskStatus.CONFIRMED:
            row["confirmed"] += 1
        elif task.status == TaskStatus.AWAITING_CONFIRMATION:
            row["awaiting"] += 1
        if task.is_overdue(now):
            row["overdue"] += 1
    for row in stats.values():
        if row["total"]:
            row["percent"] = round(row["confirmed"] / row["total"] * 100)
    return stats