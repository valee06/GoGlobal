from django.core.validators import RegexValidator
from django.db import models
from django.db.models import Q


class ReminderStatus(models.TextChoices):
    SCHEDULED = "scheduled", "Запланировано"
    PROCESSING = "processing", "Обрабатывается"
    SENT = "sent", "Принято SMTP-сервером"
    FAILED = "failed", "Явный отказ отправки"
    DELIVERY_UNKNOWN = "delivery_unknown", "Результат неизвестен"
    CANCELLED = "cancelled", "Отменено"


class Reminder(models.Model):
    task = models.ForeignKey(
        "exchange.PersonalTask",
        on_delete=models.CASCADE,
        related_name="reminders",
    )

    # UTC-момент отправки; timezone пользователя в уникальный ключ не входит.
    scheduled_at = models.DateTimeField()

    # Дедлайн задачи, для которого рассчитана эта запись.
    # Позволяет отличить перенос срока от повторного пересчёта.
    source_due_at = models.DateTimeField(
        null=True,
        blank=True,
    )
    status = models.CharField(
        max_length=24,
        choices=ReminderStatus.choices,
        default=ReminderStatus.SCHEDULED,
    )

    # Идентификатор конкретной попытки, а не самого напоминания.
    attempt_id = models.UUIDField(
        null=True,
        blank=True,
        unique=True,
    )
    reserved_until = models.DateTimeField(
        null=True,
        blank=True,
    )

    # Заполняется только после подтверждения принятия SMTP-сервером.
    sent_at = models.DateTimeField(
        null=True,
        blank=True,
    )

    # Без SMTP-ответов, email, паролей и текста письма.
    reason_code = models.CharField(
        max_length=64,
        blank=True,
        default="",
        validators=[
            RegexValidator(
                regex=r"\A[a-z0-9_]*\Z",
                message="Используйте безопасный технический код ошибки.",
            )
        ],
    )

    is_archived = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["scheduled_at", "id"]

        constraints = [
            models.UniqueConstraint(
                fields=["task", "scheduled_at"],
                name="unique_reminder_task_schedule",
            ),
            models.CheckConstraint(
                condition=Q(status__in=ReminderStatus.values),
                name="reminder_status_valid",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        status=ReminderStatus.SENT,
                        sent_at__isnull=False,
                    )
                    | (
                        ~Q(status=ReminderStatus.SENT)
                        & Q(sent_at__isnull=True)
                    )
                ),
                name="reminder_sent_timestamp_matches",
            ),
            models.CheckConstraint(
                condition=(
                    ~Q(status=ReminderStatus.PROCESSING)
                    | Q(
                        attempt_id__isnull=False,
                        reserved_until__isnull=False,
                    )
                ),
                name="reminder_processing_has_reservation",
            ),
        ]

        indexes = [
            models.Index(
                fields=["status", "scheduled_at"],
                name="reminder_due_idx",
            ),
        ]