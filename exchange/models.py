from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone


class University(models.Model):
    """Вуз (отправляющий/принимающий). Часовой пояс нужен для правил ввода сроков."""
    name = models.CharField(max_length=255, unique=True)
    city = models.CharField(max_length=255, blank=True)
    country = models.CharField(max_length=255, blank=True)
    timezone = models.CharField(max_length=64, default="Europe/Moscow")
    is_archived = models.BooleanField(default=False)  # удаления нет, только архив

    def __str__(self):
        return self.name


class ExchangeRoute(models.Model):
    """Маршрут обмена между двумя вузами. Владелец чек-листа."""
    name = models.CharField(max_length=255)
    from_university = models.ForeignKey(
        University, on_delete=models.PROTECT, related_name="routes_from")
    to_university = models.ForeignKey(
        University, on_delete=models.PROTECT, related_name="routes_to")
    is_archived = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=~Q(from_university=models.F("to_university")),
                name="route_universities_differ",
            ),
        ]

    def __str__(self):
        return self.name


class Stage(models.IntegerChoices):
    """Этапы обмена."""
    PREPARATION = 1, "Подготовка"
    STAY = 2, "Пребывание"
    RETURN = 3, "Возвращение"


class ChecklistItem(models.Model):
    """Общий пункт чек-листа маршрута, привязан к этапу."""
    route = models.ForeignKey(
        ExchangeRoute, on_delete=models.CASCADE, related_name="checklist_items")
    stage = models.PositiveSmallIntegerField(choices=Stage.choices)
    title = models.CharField(max_length=255)
    display_order = models.PositiveIntegerField(default=0)
    is_archived = models.BooleanField(default=False)

    class Meta:
        ordering = ["stage", "display_order", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["route", "stage", "display_order"],
                name="unique_item_order_per_stage",
            ),
        ]

    def __str__(self):
        return self.title


class ExchangeParticipation(models.Model):
    """Участие студента в обмене: маршрут + текущий этап.

    buddy здесь нет нарочно: назначение — только через BuddyAssignment
    и сервис assign_buddy(), не через редактирование участия.
    """
    student = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name="participations")
    curator = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="curated_participations")
    route = models.ForeignKey(
        ExchangeRoute, on_delete=models.PROTECT, related_name="participations")
    current_stage = models.PositiveSmallIntegerField(
        choices=Stage.choices, default=Stage.PREPARATION)
    is_completed = models.BooleanField(default=False)
    completed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            # один активный обмен на студента
            models.UniqueConstraint(
                fields=["student"],
                condition=Q(is_completed=False),
                name="one_active_participation_per_student",
            ),
        ]

    def __str__(self):
        return f"{self.student.email} — {self.route.name}"


class BuddyAssignment(models.Model):
    """Назначение buddy на участие.

    История неизменна: завершение = выставить ended_at, не удалять.
    """
    participation = models.ForeignKey(
        ExchangeParticipation, on_delete=models.CASCADE,
        related_name="buddy_assignments")
    buddy = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="assignments")
    assigned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="made_assignments")
    assigned_at = models.DateTimeField(default=timezone.now)
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            # не более одного активного назначения на участие
            models.UniqueConstraint(
                fields=["participation"],
                condition=Q(ended_at__isnull=True),
                name="one_active_buddy_per_participation",
            ),
        ]


class TaskStatus(models.TextChoices):
    """Статусы персональной задачи"""
    PENDING = "pending", "Ожидает выполнения"
    AWAITING_CONFIRMATION = "awaiting_confirmation", "На проверке"
    CONFIRMED = "confirmed", "Подтверждена"
    NEEDS_REVISION = "needs_revision", "Возвращена на доработку"


class PersonalTask(models.Model):
    """Персональная задача студента по пункту чек-листа его маршрута.
    Назначение — только через services.assign_task(): там проверки прав,
    атомарность и идемпотентность (повторный запрос не создаёт дубликат
    и не затирает состояние уже существующей задачи)."""
    participation = models.ForeignKey(
        ExchangeParticipation, on_delete=models.CASCADE, related_name="tasks")
    item = models.ForeignKey(
        ChecklistItem, on_delete=models.PROTECT, related_name="personal_tasks")
    status = models.CharField(
        max_length=32, choices=TaskStatus.choices, default=TaskStatus.PENDING)
    due_at = models.DateTimeField(
        null=True, blank=True)  # срок; None — задача без дедлайна и напоминаний
    assigned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="assigned_tasks")

    # Поля подачи и проверки. Заполняет только жизненный цикл задачи,
    # напрямую формами не редактируются.
    submission_comment = models.TextField(blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        null=True, blank=True, related_name="reviewed_tasks")
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_comment = models.TextField(blank=True)  # причина возврата на доработку

    is_archived = models.BooleanField(default=False)  # архив при смене этапа

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["item__stage", "item__display_order", "id"]
        constraints = [
            # защита повторов: один пункт маршрута = одна задача на участие
            models.UniqueConstraint(
                fields=["participation", "item"],
                name="one_task_per_item_per_participation",
            ),
        ]
        indexes = [
            models.Index(fields=["participation", "status"]),
        ]

    def is_overdue(self, now=None):
        """просрочка — вычисляемый признак, статус задачи не меняется.
        Истинно только для неархивной задачи в pending/needs_revision
        с заданным сроком строго в прошлом."""
        now = now or timezone.now()
        return (not self.is_archived
                and self.status in (TaskStatus.PENDING, TaskStatus.NEEDS_REVISION)
                and self.due_at is not None and self.due_at < now)

    def __str__(self):
        return f"{self.item.title} — {self.participation.student.email}"
    


class InstructionStatus(models.TextChoices):
    """Статусы инструкции маршрута."""
    DRAFT = "draft", "Черновик"
    PUBLISHED = "published", "Опубликована"
    ARCHIVED = "archived", "В архиве"


class Instruction(models.Model):
    """Инструкция маршрута.

    Черновик виден только кураторам. Опубликованная — студентам и buddy
    маршрута и AI; архивная исключается из выдачи и поиска ответов AI.
    Актуальность — по verified_at и настраиваемому периоду перепроверки
    (settings.INSTRUCTION_REVIEW_PERIOD_DAYS), а не константе в коде.
    """
    route = models.ForeignKey(
        ExchangeRoute, on_delete=models.CASCADE, related_name="instructions")
    title = models.CharField(max_length=255)
    body = models.TextField(blank=True)
    source = models.CharField(max_length=500, blank=True)  # ссылка/название источника
    verified_at = models.DateTimeField(
        null=True, blank=True)  # дата последней проверки актуальности
    status = models.CharField(
        max_length=16, choices=InstructionStatus.choices,
        default=InstructionStatus.DRAFT)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name="created_instructions")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["route", "title", "id"]

    def is_publishable(self):
        """Публикация требует непустых текста, источника, даты проверки, маршрута."""
        return bool(self.route_id and self.body.strip()
                    and self.source.strip() and self.verified_at)

    def is_stale(self, now=None):
        """Истёк срок перепроверки. Отсутствие даты = неактуально."""
        now = now or timezone.now()
        if not self.verified_at:
            return True
        from datetime import timedelta
        return (self.verified_at
                + timedelta(days=settings.INSTRUCTION_REVIEW_PERIOD_DAYS)) <= now

    def __str__(self):
        return f"{self.title} ({self.get_status_display()})"


class ProblemCategory(models.Model):
    """Категория проблемы для поиска помощи."""
    name = models.CharField(max_length=255, unique=True)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    display_order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["display_order", "name", "id"]

    def __str__(self):
        return self.name


class ResponsibleContact(models.Model):
    """Контакт ответственной службы/лица.

    work_schedule — свободный текст графика с часовым поясом, хранится
    отдельно от зоны ответственности; доступность по текущему времени
    на прототипе не вычисляется.
    """
    name = models.CharField(max_length=255)  # имя или название службы
    responsibility = models.CharField(max_length=500, blank=True)  # зона ответственности
    contact_type = models.CharField(max_length=50)  # email, telegram, phone, url
    contact_value = models.CharField(max_length=255)
    work_schedule = models.TextField(blank=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name", "id"]

    def is_verified(self, now=None):
        """Контакт подтверждён: дата проверки есть и период не истёк."""
        now = now or timezone.now()
        if not self.verified_at:
            return False
        from datetime import timedelta
        return (self.verified_at
                + timedelta(days=settings.CONTACT_REVIEW_PERIOD_DAYS)) > now

    def external_url(self):
        """Внешний переход по типу и значению контакта.

        Неизвестный/свободный тип: значение возвращается как есть,
        если это http(s)-ссылка; иначе перехода нет (только копирование).
        """
        value = self.contact_value.strip()
        kind = self.contact_type.strip().lower()
        if kind == "email":
            return f"mailto:{value}"
        if kind == "phone":
            return f"tel:{value}"
        if kind == "telegram":
            return f"https://t.me/{value.lstrip('@')}"
        if value.startswith(("http://", "https://")):
            return value
        return ""

    def __str__(self):
        return self.name


class HelpRouting(models.Model):
    """Правило обращения по маршруту: категория → первые действия и контакт.

    priority — неотрицательный, меньше = раньше в выдаче.
    Дубликат действующей тройки маршрут+категория+контакт запрещён.
    """
    route = models.ForeignKey(
        ExchangeRoute, on_delete=models.CASCADE, related_name="help_routings")
    category = models.ForeignKey(
        ProblemCategory, on_delete=models.PROTECT, related_name="routings")
    contact = models.ForeignKey(
        ResponsibleContact, on_delete=models.PROTECT,
        null=True, blank=True, related_name="routings")
    first_steps = models.TextField(blank=True)  # первые действия при проблеме
    priority = models.PositiveIntegerField(default=0)
    is_archived = models.BooleanField(default=False)

    class Meta:
        ordering = ["priority", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["route", "category", "contact"],
                condition=Q(is_archived=False),
                name="unique_active_help_triple",
            ),
        ]

    def __str__(self):
        return f"{self.route.name} / {self.category.name} (p{self.priority})"