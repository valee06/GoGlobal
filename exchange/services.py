from functools import partial
from django.utils.translation import gettext as ui_gettext
from django.db import transaction
from django.utils import timezone

from accounts.audit import record_domain_event
from accounts.emails import MailResult, send_deadline_changed
from accounts.models import User
from .models import (
    BuddyAssignment, ExchangeParticipation, HelpRouting, Instruction,
    InstructionStatus, PersonalTask, ProblemCategory, ResponsibleContact,
    Stage, TaskStatus,
)

from .notifications import (
    send_buddy_assigned,
    send_task_assigned,
    send_task_submitted,
    send_task_reviewed,
    send_participation_changed,
)
from .permissions import (can_assign_item, can_edit_participation,
                          can_view_participation, is_active_buddy,
                          is_responsible_for_task)
from .reminders import recalculate_reminders
from .timezones import task_zoneinfo

class PermissionDenied_(Exception):
    pass


def lock_personal_task(task_id):
    """Перечитать и заблокировать студента, участие и задачу по порядку."""
    participation_id, student_id = PersonalTask.objects.values_list(
        "participation_id", "participation__student_id",
    ).get(pk=task_id)

    try:
        User.objects.select_for_update(no_key=True).get(pk=student_id)
        ExchangeParticipation.objects.select_for_update(no_key=True).get(
            pk=participation_id,
        )
    except (User.DoesNotExist, ExchangeParticipation.DoesNotExist):
        raise PersonalTask.DoesNotExist from None

    return (
        PersonalTask.objects.select_for_update(of=("self",), no_key=True)
        .select_related("item", "participation__student", "participation__route")
        .get(pk=task_id)
    )


def change_stage(user, participation, new_stage, *, forward_only=False):
    """Смена текущего этапа участия.

    Используется и кнопкой «перевести на следующий этап», и формой
    редактирования участия. Неархивные задачи всех этапов, кроме нового,
    архивируются: они исчезают из текущего чек-листа и отправки
    напоминаний, но остаются в статистике своего этапа.
    Произвольного архивирования задач вне смены этапа/завершения
    обмена в системе нет.

    Событие stage.change пишется в аудит: старый и новый этап кодируются
    в reason_code вида from_1_to_2 (payload в журнале не хранится),
    чтобы планировщик напоминаний мог восстановить состояние по аудиту.
    """
    if new_stage not in Stage.values:
        raise ValueError(ui_gettext('Неизвестный этап'))
    with transaction.atomic():
        participation = ExchangeParticipation.objects.select_for_update().get(
            pk=participation.pk,
        )
        if not can_edit_participation(user, participation):
            raise PermissionDenied_(ui_gettext('Нет права менять это участие'))

        old_stage = participation.current_stage
        if new_stage == old_stage or (forward_only and new_stage < old_stage):
            return participation
        participation.current_stage = new_stage
        participation.save(update_fields=["current_stage"])
        archived_ids = list(
            participation.tasks
            .filter(is_archived=False)
            .exclude(item__stage=new_stage)
            .values_list("id", flat=True))
        if archived_ids:
            PersonalTask.objects.filter(id__in=archived_ids).update(
                is_archived=True, updated_at=timezone.now())
        record_domain_event(
            operation="stage.change", object_type="participation",
            result="success", actor_id=user.id, object_id=participation.pk,
            reason_code=f"from_{old_stage}_to_{new_stage}",
        )
        transaction.on_commit(
            partial(
                send_participation_changed,
                participation.pk,
                event="stage",
                expected=new_stage,
                previous=old_stage,
            )
        )
    # напоминания архивных задач больше не нужны;
    # сбой планировщика не откатывает смену этапа
    for task_id in archived_ids:
        recalculate_reminders(task_id)
    return participation


def advance_stage(user, participation):
    """Перевод этапа 1→2→3, только вперёд."""
    if participation.current_stage >= Stage.RETURN:
        raise ValueError(ui_gettext('Участие уже на последнем этапе'))
    return change_stage(
        user, participation, participation.current_stage + 1,
        forward_only=True,
    )

def complete_exchange(user, participation):
    """Завершение обмена. Обезличивание — отдельная карточка;
    здесь участие ставится в очередь на очистку (privacy.cleanup_scheduled)."""
    with transaction.atomic():
        participation = ExchangeParticipation.objects.select_for_update().get(
            pk=participation.pk,
        )
        if not can_edit_participation(user, participation):
            raise PermissionDenied_(ui_gettext('Нет права завершать это участие'))

        participation.is_completed = True
        participation.completed_at = timezone.now()
        participation.save(update_fields=["is_completed", "completed_at"])
        active = participation.buddy_assignments.filter(ended_at__isnull=True)
        active.update(ended_at=timezone.now())  # назначение buddy закрывается
        # завершение обмена архивирует все оставшиеся задачи
        archived_ids = list(
            participation.tasks.filter(is_archived=False)
            .values_list("id", flat=True))
        if archived_ids:
            PersonalTask.objects.filter(id__in=archived_ids).update(
                is_archived=True, updated_at=timezone.now())
        # завершение запускает обезличивание - фиксируем
        # постановку в очередь с минимальными идентификаторами
        record_domain_event(
            operation="privacy.cleanup_scheduled",
            object_type="participation",
            result="success", actor_id=user.id,
            object_id=participation.pk,
            reason_code="exchange_completed",
        )
        transaction.on_commit(
            partial(
                send_participation_changed,
                participation.pk,
                event="completed",
                expected=participation.completed_at,
            )
        )
    # напоминания по архивным задачам отменяются; сбой планировщика
    # не откатывает завершение обмена
    for task_id in archived_ids:
        recalculate_reminders(task_id)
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
        raise PermissionDenied_(ui_gettext('Только закреплённый куратор назначает buddy'))
    if not is_active_buddy(buddy):
        raise ValueError(ui_gettext('Buddy должен быть одобренным активным пользователем с ролью buddy'))
    with transaction.atomic():
        # блокируем участие: параллельное назначение не создаст дубликат
        participation = (ExchangeParticipation.objects
                         .select_for_update().get(pk=participation.pk))
        if participation.is_completed:
            raise ValueError(ui_gettext('Обмен завершён — назначение невозможно'))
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
        # письмо buddy после фиксации транзакции: сбой отправки
        # не откатывает назначение, а идемпотентный повтор формы
        # сюда не доходит — дублей писем нет
        transaction.on_commit(
            partial(send_buddy_assigned, assignment.pk)
        )
        return assignment
    

def end_assignment(user, assignment):
    """Завершить назначение buddy с сохранением истории."""
    with transaction.atomic():
        participation = ExchangeParticipation.objects.select_for_update().get(
            pk=assignment.participation_id,
        )
        if not can_edit_participation(user, participation):
            raise PermissionDenied_(
                ui_gettext('Нет права завершать это назначение'),
            )

        current = participation.buddy_assignments.get(pk=assignment.pk)
        if current.ended_at is None:
            current.ended_at = timezone.now()
            current.save(update_fields=["ended_at"])
            record_domain_event(
                operation="buddy.end",
                object_type="participation",
                result="success",
                actor_id=user.id,
                object_id=participation.pk,
            )

    assignment.ended_at = current.ended_at
    return assignment


# Персональные задачи

def assign_task(user, participation, item, due_at=None):
    """Назначить студенту задачу по пункту чек-листа его маршрута.

    Повторный запрос с тем же пунктом вернёт
    существующую задачу, не создавая дубликат.
    Возвращает (task, created).
    """
    with transaction.atomic():
        participation = ExchangeParticipation.objects.select_for_update().get(
            pk=participation.pk,
        )

        if item.route_id != participation.route_id:
            raise ValueError(
                ui_gettext('Пункт не принадлежит маршруту участия'),
            )
        if not can_assign_item(user, participation, item):
            raise PermissionDenied_(ui_gettext(
                'Назначать задачи этого этапа может только ответственный '
                'за этап (куратор — preparation/return, действующий buddy — stay)'
            ))
        if due_at is not None and due_at <= timezone.now():
            raise ValueError(ui_gettext('Срок задачи должен быть в будущем'))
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
        transaction.on_commit(
            partial(send_task_assigned, task.pk)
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
    with transaction.atomic():
        task = lock_personal_task(task.pk)

        if not is_responsible_for_task(user, task):
            raise PermissionDenied_(ui_gettext(
                'Срок меняет только ответственный за этап задачи '
                '(куратор — preparation/return, действующий buddy — stay)'
            ))
        if due_at is not None and due_at <= timezone.now():
            raise ValueError(ui_gettext('Срок задачи должен быть в будущем'))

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
    if not PersonalTask.objects.filter(
        pk=task.pk,
        is_archived=False,
        participation__is_completed=False,
        participation__student__is_active=True,
        participation__student__notifications_enabled=True,
        participation__student__notification_channel="email",
        participation__student__consent_revoked_at__isnull=True,
        participation__student__anonymized_at__isnull=True,
    ).exists():
        return task
    try:
        result = send_deadline_changed(
            task, display_tz=task_zoneinfo(task))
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
        raise PermissionDenied_(ui_gettext('Нет права видеть задачи этого участия'))
    if user.role == User.Role.STUDENT and not user.profile_complete:
        raise PermissionDenied_(ui_gettext('Сначала заполните анкету в личном кабинете'))
    qs = participation.tasks.filter(is_archived=False).select_related("item")
    if user.role in (User.Role.STUDENT, User.Role.BUDDY):
        qs = qs.filter(item__stage=participation.current_stage)
    return qs


def change_route(user, participation, new_route):
    """Сменить маршрут, сохранив архив задач прежнего маршрута."""
    if new_route.is_archived:
        raise ValueError(ui_gettext('Маршрут в архиве'))
    with transaction.atomic():
        participation = ExchangeParticipation.objects.select_for_update().get(pk=participation.pk)
        if not can_edit_participation(user, participation):
            raise PermissionDenied_(ui_gettext('Только закреплённый куратор меняет маршрут участия'))
        if new_route.pk == participation.route_id:
            return participation

        old_route_name = participation.route.name
        participation.route = new_route
        participation.save(update_fields=['route'])
        archived_ids = list(participation.tasks.filter(is_archived=False).exclude(item__route=new_route).values_list('pk', flat=True))
        if archived_ids:
            PersonalTask.objects.filter(pk__in=archived_ids).update(
                is_archived=True,
                updated_at=timezone.now(),
            )

        transaction.on_commit(
            partial(
                send_participation_changed,
                participation.pk,
                event="route",
                expected=new_route.pk,
                previous=old_route_name,
            )
        )

    for task_id in archived_ids:
        recalculate_reminders(task_id)
    return participation


def submit_task(user, task, comment=''):
    """Подать собственную задачу на проверку."""
    with transaction.atomic():
        task = lock_personal_task(task.pk)
        participation = task.participation

        if user.pk != participation.student_id:
            raise PermissionDenied_(ui_gettext(
                'Отметить выполнение может только студент, которому назначена задача'
            ))
        if not participation.student.profile_complete:
            raise PermissionDenied_(
                ui_gettext('Сначала заполните анкету в личном кабинете'),
            )
        if task.is_archived or participation.is_completed or task.item.stage != participation.current_stage:
            raise ValueError(ui_gettext('Задача недоступна для подачи'))
        if task.status not in (TaskStatus.PENDING, TaskStatus.NEEDS_REVISION):
            raise ValueError(ui_gettext('Задача уже отправлена на проверку или подтверждена'))
        task.status = TaskStatus.AWAITING_CONFIRMATION
        task.submission_comment = (comment or '').strip()
        task.submitted_at = timezone.now()
        task.reviewed_by = None
        task.reviewed_at = None
        task.review_comment = ''
        task.save(update_fields=['status', 'submission_comment', 'submitted_at', 'reviewed_by', 'reviewed_at', 'review_comment', 'updated_at'])

        transaction.on_commit(
            partial(send_task_submitted, task.pk, task.submitted_at)
        )

    recalculate_reminders(task.pk)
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
        raise ValueError(ui_gettext('Укажите причину возврата на доработку'))
    with transaction.atomic():
        task = lock_personal_task(task.pk)
        if not is_responsible_for_task(user, task):
            raise PermissionDenied_(
                ui_gettext('Проверить задачу может только ответственный за её этап (куратор — preparation/return, действующий buddy — stay)'))
        if task.status != TaskStatus.AWAITING_CONFIRMATION:
            raise ValueError(ui_gettext('Задача не ожидает проверки'))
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
        transaction.on_commit(
            partial(send_task_reviewed, task.pk, task.reviewed_at)
        )
    # подтверждение прекращает напоминания, возврат пересчитывает расписание;
    # сбой планировщика не откатывает решение
    recalculate_reminders(task.pk)
    return task


def stage_progress(participation):
    """прогресс по этапам — confirmed этапа / все задачи этапа x 100.
    Архивные задачи учитываются в статистике своего этапа. Задачи
    прежнего маршрута (архивированные при смене маршрута) в статистику
    не входят: считается ровно то, что видно в списках. Отдельно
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
        # пункт задачи принадлежит прежнему маршруту — не считаем её
        if task.item.route_id != participation.route_id:
            continue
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



# Инструкции маршрута и поиск помощи

def _require_curator(user):
    """Управлять инструкциями и справочником помощи может только
    активный куратор."""
    if not (user.is_authenticated and user.is_active
            and user.role == User.Role.CURATOR):
        raise PermissionDenied_(
            ui_gettext('Инструкции и справочник помощи ведёт только куратор'))


def save_instruction(user, instruction=None, *, route, title, body, source,
                     verified_at):
    """Создать черновик или обновить инструкцию.

    Неполный материал сохраняется черновиком: студенту, buddy и AI он
    недоступен. Обновление атомарно: при сбое прежняя опубликованная
    версия сохраняется. Сроки персональных задач операция
    не трогает.
    """
    _require_curator(user)
    if route.is_archived:
        raise ValueError(ui_gettext('Маршрут в архиве'))
    with transaction.atomic():
        if instruction is None:
            instruction = Instruction(
                route=route, created_by=user, status=InstructionStatus.DRAFT)
        else:
            # перечитываем из БД: форма уже могла изменить объект в памяти
            instruction = (Instruction.objects
                           .select_for_update().get(pk=instruction.pk))
        instruction.title = title.strip()
        instruction.body = body
        instruction.source = source.strip()
        instruction.verified_at = verified_at
        if not instruction.title:
            raise ValueError(ui_gettext('Название инструкции обязательно'))
        instruction.save()
    return instruction


def publish_instruction(user, instruction):
    """Публикация: только с непустыми текстом, источником, датой, маршрутом.

    Статус меняется атомарно: при сбое частичной публикации нет,
    прежнее состояние сохраняется. Повторная публикация
    опубликованной инструкции идемпотентна.
    """
    _require_curator(user)
    with transaction.atomic():
        instruction = (Instruction.objects
                       .select_for_update().get(pk=instruction.pk))
        if instruction.status == InstructionStatus.ARCHIVED:
            raise ValueError(ui_gettext('Архивную инструкцию нельзя опубликовать заново'))
        if not instruction.is_publishable():
            raise ValueError(
                ui_gettext('Для публикации нужны непустые текст, источник, дата проверки и маршрут'))
        if instruction.status != InstructionStatus.PUBLISHED:
            instruction.status = InstructionStatus.PUBLISHED
            instruction.save(update_fields=["status", "updated_at"])
    return instruction


def archive_instruction(user, instruction):
    """Архивирование публикации: исключает материал из выдачи и из
    подтверждённых источников AI. Идемпотентно."""
    _require_curator(user)
    with transaction.atomic():
        instruction = (Instruction.objects
                       .select_for_update().get(pk=instruction.pk))
        if instruction.status != InstructionStatus.ARCHIVED:
            instruction.status = InstructionStatus.ARCHIVED
            instruction.save(update_fields=["status", "updated_at"])
    return instruction


def mark_instruction_verified(user, instruction, verified_at=None):
    """Куратор фиксирует результат перепроверки."""
    _require_curator(user)
    with transaction.atomic():
        instruction = (Instruction.objects
                       .select_for_update().get(pk=instruction.pk))
        instruction.verified_at = verified_at or timezone.now()
        instruction.save(update_fields=["verified_at", "updated_at"])
    return instruction


def published_instructions(route, *, for_ai=False, now=None):
    """Опубликованные инструкции маршрута.

    Черновики и архив исключены всегда. Для AI дополнительно исключаются
    просроченные материалы: без перепроверки они не являются
    подтверждённым текущим основанием. Пользователям
    просроченные показываются с предупреждением (is_stale в шаблоне).
    """
    qs = Instruction.objects.filter(
        route=route, status=InstructionStatus.PUBLISHED)
    if for_ai:
        now = now or timezone.now()
        from datetime import timedelta
        from django.conf import settings as dj_settings
        threshold = now - timedelta(
            days=dj_settings.INSTRUCTION_REVIEW_PERIOD_DAYS)
        qs = qs.filter(verified_at__gt=threshold)
    return qs

# лимит контекста адаптера YandexAdapter.generate
AI_CONTEXT_MAX_CHARS = 20000


def ai_knowledge_context(route, *, now=None, max_chars=AI_CONTEXT_MAX_CHARS):
    """Материалы базы знаний для AI-адаптера одной строкой.

    Только опубликованные проверенные инструкции маршрута
    (published_instructions с for_ai=True); каждая — с идентификатором
    источника и датой проверки, как требует раздел «Ответ ИИ» ТЗ.
    Материал, не влезающий в лимит адаптера, отбрасывается целиком:
    обрезанный посередине источник дал бы модели искажённое основание.
    Пустая база знаний возвращает пустую строку — адаптер ответит
    no_context, и интерфейс предложит переход к UC-05.
    """
    parts = []
    size = 0
    instructions = published_instructions(route, for_ai=True,
                                          now=now).order_by("id")
    for ins in instructions:
        block = (f"[{ins.pk}] {ins.title}\n"
                 f"Источник: {ins.source}\n"
                 f"Проверено: {ins.verified_at:%d.%m.%Y}\n"
                 f"{ins.body}")
        if size + len(block) > max_chars:
            continue  # слишком длинный материал пропускаем целиком
        parts.append(block)
        size += len(block) + 2  # разделитель между материалами
    return "\n\n".join(parts)

def generate_route_answer(*, route, question, adapter):
    from ai.budget import generate_with_budget

    return generate_with_budget(
        adapter=adapter,
        question=question,
        context=ai_knowledge_context(route),
    )

def save_category(user, category=None, *, name, description="",
                  display_order=0, is_active=True):
    """Создать/обновить категорию проблемы."""
    _require_curator(user)
    with transaction.atomic():
        if category is None:
            category = ProblemCategory()
        else:
            category = (ProblemCategory.objects
                        .select_for_update().get(pk=category.pk))
        category.name = name.strip()
        category.description = description
        category.display_order = display_order
        category.is_active = is_active
        if not category.name:
            raise ValueError(ui_gettext('Название категории обязательно'))
        category.save()
    return category


def save_contact(user, contact=None, *, name, contact_type, contact_value,
                 responsibility="", work_schedule="", verified_at=None,
                 is_active=True):
    """Создать/обновить контакт ответственного.

    Неполный контакт (без имени, типа или значения связи) не сохраняется
    как действующие данные.
    """
    _require_curator(user)
    with transaction.atomic():
        if contact is None:
            contact = ResponsibleContact()
        else:
            contact = (ResponsibleContact.objects
                       .select_for_update().get(pk=contact.pk))
        contact.name = name.strip()
        contact.contact_type = contact_type.strip().lower()
        contact.contact_value = contact_value.strip()
        contact.responsibility = responsibility
        contact.work_schedule = work_schedule
        contact.verified_at = verified_at
        contact.is_active = is_active
        if not (contact.name and contact.contact_type
                and contact.contact_value):
            raise ValueError(ui_gettext('Контакт требует имя, тип и значение связи'))
        contact.save()
    return contact


def mark_contact_verified(user, contact, verified_at=None):
    """Куратор отмечает проверку контакта."""
    _require_curator(user)
    with transaction.atomic():
        contact = (ResponsibleContact.objects
                   .select_for_update().get(pk=contact.pk))
        contact.verified_at = verified_at or timezone.now()
        contact.save(update_fields=["verified_at"])
    return contact


def save_help_routing(user, routing=None, *, route, category, contact=None,
                      first_steps="", priority=0, is_archived=False):
    """Создать/обновить правило обращения.

    Приоритет неотрицательный; дубликат действующей тройки
    маршрут+категория+контакт запрещён ограничением БД и проверяется
    здесь для понятной ошибки.
    """
    _require_curator(user)
    if priority < 0:
        raise ValueError(ui_gettext('Приоритет не может быть отрицательным'))
    if route.is_archived:
        raise ValueError(ui_gettext('Маршрут в архиве'))
    with transaction.atomic():
        if routing is None:
            routing = HelpRouting(route=route, category=category)
        else:
            routing = (HelpRouting.objects
                       .select_for_update().get(pk=routing.pk))
        duplicate = (HelpRouting.objects
                     .filter(route=route, category=category,
                             contact=contact, is_archived=False)
                     .exclude(pk=routing.pk).exists())
        if not is_archived and duplicate:
            raise ValueError(
                ui_gettext('Такое правило (маршрут, категория, контакт) уже существует'))
        routing.route = route
        routing.category = category
        routing.contact = contact
        routing.first_steps = first_steps
        routing.priority = priority
        routing.is_archived = is_archived
        routing.save()
    return routing


def help_entries(route, *, curator=None, now=None):
    """Поиск помощи по маршруту: активные категории и неархивные
    правила в порядке приоритета.

    Возвращает список словарей по активным категориям, у которых есть
    действующие правила маршрута. Контакт показывается, только если он
    активен и подтверждён; иначе — резервный контакт куратора,
    а без него — отметка об отсутствии настройки.
    """
    now = now or timezone.now()
    routings = (HelpRouting.objects
                .filter(route=route, is_archived=False,
                        category__is_active=True)
                .select_related("category", "contact")
                .order_by("category__display_order", "category__name",
                          "priority", "id"))
    entries = []
    for r in routings:
        contact = r.contact
        shown_contact, fallback = None, False
        if contact is not None and contact.is_active and contact.is_verified(now):
            shown_contact = contact
        elif curator is not None and curator.email:
            # резервный контакт куратора
            shown_contact = {
                "name": curator.full_name or curator.email,
                "responsibility": "Куратор программы (резервный контакт)",
                "contact_type": "email",
                "contact_value": curator.email,
                "work_schedule": "",
                "verified_at": None,
                "external_url": f"mailto:{curator.email}",
            }
            fallback = True
        entries.append({
            "category": r.category,
            "routing_id": r.pk,
            "first_steps": r.first_steps,
            "priority": r.priority,
            "contact": shown_contact,
            "is_fallback": fallback,
            "configured": shown_contact is not None,
        })
    return entries


AI_HELP_CONTEXT_MAX_CHARS = 4000
# Идентификаторы источников-контактов не пересекаются с pk инструкций
# (положительные числа) и справкой платформы [0].
AI_HELP_SOURCE_BASE = 1_000_000


def ai_help_context(route, *, curator=None, now=None,
                    max_chars=AI_HELP_CONTEXT_MAX_CHARS):
    """Проверенные контакты помощи маршрута для AI-адаптера.

    Правила показа — те же, что у страницы «К кому обратиться»
    (help_entries): активные категории, неархивные правила, контакт
    только активный и проверенный, иначе резервный контакт куратора.
    Непроверенные и неактивные контакты в контекст не попадают: ИИ
    опирается только на данные, которые пользователь видит сам, и не
    может выдумать контакт — подходящих материалов тогда просто нет.
    Правила без подтверждённого контакта источником не становятся:
    честный fallback остаётся странице «К кому обратиться».

    Возвращает пару (текст контекста, источники для показа цитат).
    Блок, не влезающий в лимит, отбрасывается целиком.
    """
    def field(contact, name):
        if isinstance(contact, dict):
            return contact.get(name)
        return getattr(contact, name)

    parts, sources, size = [], [], 0
    for entry in help_entries(route, curator=curator, now=now):
        if not entry["configured"]:
            continue
        contact = entry["contact"]
        source_id = AI_HELP_SOURCE_BASE + entry["routing_id"]
        category_name = str(entry["category"])
        kind = "проверенный контакт помощи маршрута"
        if entry["is_fallback"]:
            kind += " (резервный — куратор)"
        lines = [
            f"[{source_id}] Категория: {category_name}",
            f"Тип: {kind}",
        ]
        first_steps = (entry["first_steps"] or "").strip()
        if first_steps:
            lines.append(f"Первые действия: {first_steps}")
        contact_type = (field(contact, "contact_type") or "").strip()
        contact_value = (field(contact, "contact_value") or "").strip()
        responsibility = (field(contact, "responsibility") or "").strip()
        if responsibility:
            lines.append(f"Зона ответственности: {responsibility}")
        lines.append(
            f"Контакт: {field(contact, 'name')} — "
            f"{contact_type}: {contact_value}")
        schedule = (field(contact, "work_schedule") or "").strip()
        if schedule:
            lines.append(f"График: {schedule}")
        verified_at = field(contact, "verified_at")
        if verified_at:
            lines.append(f"Проверено: {verified_at:%d.%m.%Y}")
        block = "\n".join(lines)
        if size + len(block) > max_chars:
            continue
        parts.append(block)
        size += len(block) + 2  # разделитель между материалами

        url = field(contact, "external_url")
        if callable(url):
            url = url()
        sources.append({
            "id": source_id,
            "title": category_name,
            "source": (f"{field(contact, 'name')} — "
                       f"{contact_type}: {contact_value}"),
            "verified_at": verified_at,
            "url": url or "",
        })
    return "\n\n".join(parts), sources
