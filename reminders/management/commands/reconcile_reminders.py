from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from exchange.models import PersonalTask
from reminders.planning import recalculate_task


class Command(BaseCommand):
    help = "Reconcile reminder schedules without sending email."

    def add_arguments(self, parser):
        group = parser.add_mutually_exclusive_group(required=True)
        group.add_argument(
            "--all",
            action="store_true",
            dest="all_tasks",
        )
        group.add_argument("--task-id", type=int)

    def handle(self, *args, **options):
        if not getattr(
            settings,
            "REMINDERS_PLANNING_ENABLED",
            False,
        ):
            raise CommandError("reminder_planning_disabled")

        tasks = PersonalTask.objects.order_by("pk")
        task_id = options["task_id"]

        if task_id is not None:
            if (
                task_id <= 0
                or not tasks.filter(pk=task_id).exists()
            ):
                raise CommandError("task_not_found")
            tasks = tasks.filter(pk=task_id)

        processed = 0
        failed = 0

        for pk in tasks.values_list(
            "pk", flat=True
        ).iterator(chunk_size=200):
            try:
                recalculate_task(
                    pk,
                    channel_available=True,
                )
            except PersonalTask.DoesNotExist:
                # Задачу могли удалить после чтения её ID.
                continue
            except Exception as exc:
                failed += 1
                self.stderr.write(
                    f"event=reminder.reconcile_failed "
                    f"task_id={pk} "
                    f"error_type={type(exc).__name__}"
                )
            else:
                processed += 1

        self.stdout.write(
            f"event=reminder.reconcile_finished "
            f"processed={processed} failed={failed}"
        )

        if failed:
            raise CommandError(
                "reminder_reconciliation_incomplete"
            )