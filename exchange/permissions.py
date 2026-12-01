from accounts.models import User

from .models import Stage


def is_active_curator(user):
    return (user.is_authenticated and user.is_active
            and user.role == User.Role.CURATOR and user.is_approved)


def is_active_buddy(user):
    return (user.is_authenticated and user.is_active
            and user.role == User.Role.BUDDY and user.is_approved)


# объектный уровень 

def can_manage_catalog(user):
    """Вузы, маршруты, пункты чек-листа — только одобренный куратор (FR-30, FR-31)."""
    return is_active_curator(user)


def can_view_participation(user, p):
    if not (user.is_authenticated and user.is_active and user.is_approved):
        return False
    if user.role == User.Role.STUDENT:
        return p.student_id == user.id            # студент — только своё
    if user.role == User.Role.CURATOR:
        return p.curator_id == user.id            # куратор — только своих студентов
    if user.role == User.Role.BUDDY:
        return p.buddy_assignments.filter(        # buddy — только действующие подопечные
            buddy=user, ended_at__isnull=True).exists()
    return False


def can_edit_participation(user, p):
    """маршрут и этап меняет только закреплённый куратор и только в активном обмене."""
    return is_active_curator(user) and p.curator_id == user.id and not p.is_completed


# полевой уровень 

PARTICIPATION_EDITABLE_FIELDS = {"route", "current_stage"}
# Закрытые поля: student, curator задаются при создании; buddy — НИКОГДА,
# назначение идёт только через BuddyAssignment (запрет прямого назначения).

def buddy_has_active_ward_on_route(user, route_id):
    """У buddy есть действующий подопечный на этом маршруте."""
    return (is_active_buddy(user)
            and user.assignments.filter(
                ended_at__isnull=True,
                participation__route_id=route_id,
                participation__is_completed=False).exists())


def can_create_shared_item(user, route):
    """пункты создаёт куратор (любые) и buddy — только этапа stay на маршрутах своих действующих подопечных."""
    if is_active_curator(user):
        return True
    return buddy_has_active_ward_on_route(user, route.pk)


def can_edit_shared_item(user, item):
    """Buddy редактирует только пункты этапа stay; после отзыва назначения
    право сохраняется, только если есть другой действующий подопечный
    этого маршрута."""
    if is_active_curator(user):
        return True
    return (item.stage == Stage.STAY
            and not item.is_archived
            and buddy_has_active_ward_on_route(user, item.route_id))


CHECKLIST_ITEM_EDITABLE_FIELDS = {"title", "stage", "display_order"}
# route после создания закрыт: перенос пункта = архив + новый пункт.

# buddy редактирует пункты этапа stay и не меняет их этап
BUDDY_ITEM_EDITABLE_FIELDS = {"title", "display_order"}

# персональные задачи 

def can_view_task(user, task):
    """задачу читают студент-владелец, его куратор
    и действующий buddy. Студент и buddy видят только задачи текущего
    этапа участия; куратор — все этапы своих студентов (история прогресса).
    Студенту с незаполненной анкетой задачи закрыты."""
    p = task.participation
    if not can_view_participation(user, p):
        return False
    if user.role == User.Role.STUDENT:
        # незавершённая анкета блокирует и чтение, и прямые URL
        return user.profile_complete and task.item.stage == p.current_stage
    if user.role == User.Role.BUDDY:
        return task.item.stage == p.current_stage
    return True


def is_responsible_for_task(user, task):
    """Ответственный за задачу по её этапу:
    preparation и return — куратор, stay — buddy.
    Архивные задачи и завершённые обмены неизменяемы."""
    p = task.participation
    if task.is_archived or p.is_completed:
        return False
    if task.item.stage == Stage.STAY:
        return (is_active_buddy(user)
                and p.buddy_assignments.filter(
                    buddy=user, ended_at__isnull=True).exists())
    return can_edit_participation(user, p)


def can_assign_item(user, participation, item):
    """FR-16: назначаются только активные пункты ТЕКУЩЕГО этапа участия,
    и только тем, кто отвечает за этот этап (куратор — 1/3, buddy — 2)."""
    if participation.is_completed or item.is_archived:
        return False
    if item.stage != participation.current_stage:
        return False
    if item.stage == Stage.STAY:
        return (is_active_buddy(user)
                and participation.buddy_assignments.filter(
                    buddy=user, ended_at__isnull=True).exists())
    return can_edit_participation(user, participation)


# Полевой уровень: формой меняется только срок; статус, подача и решение
# проверяющего — только через сервисы жизненного цикла.
TASK_EDITABLE_FIELDS = {"due_at"}