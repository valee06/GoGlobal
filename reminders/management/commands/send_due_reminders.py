from django.core.management.base import BaseCommand, CommandError

from reminders.clocks import SystemClock
from reminders.models import Reminder, ReminderStatus
from reminders.scheduling import as_utc
from reminders.services import send_due_reminder


class Command(BaseCommand):
    help = "Проверить или обработать напоминания, готовые к отправке."

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Обработать напоминания. Без флага показывается число кандидатов.",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=100,
            help="Максимальное число записанных результатов за один проход.",
        )

    def handle(self, *args, **options):
        limit = options["limit"]
        if limit < 1:
            raise CommandError("--limit должен быть положительным числом.")

        now = as_utc(SystemClock().now())
        candidates = Reminder.objects.filter(
            status=ReminderStatus.SCHEDULED,
            is_archived=False,
            attempt_id__isnull=True,
            scheduled_at__lte=now,
        ).order_by("scheduled_at", "pk")

        if not options["apply"]:
            self.stdout.write(f"Кандидатов к обработке: {candidates.count()}.")
            return

        recorded = 0
        skipped = 0

        for reminder_id in candidates.values_list("pk", flat=True).iterator():
            if send_due_reminder(reminder_id):
                recorded += 1
                if recorded == limit:
                    break
            else:
                skipped += 1

        self.stdout.write(
            f"Записано результатов: {recorded}. Пропущено: {skipped}."
        )