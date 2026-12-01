from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings

from exchange.models import TaskStatus
from exchange.services import assign_task
from reminders.models import Reminder, ReminderStatus
from tests import test_reminder_integration as integration_fixtures


@override_settings(REMINDERS_PLANNING_ENABLED=True)
class ReconciliationTests(TestCase):
    # Используем только подготовку тестовых данных прошлого файла.
    setUp = integration_fixtures.ReminderIntegrationTests.setUp

    def missed_assignment(self):
        # Имитируем потерянный вызов после назначения.
        with patch("exchange.services.recalculate_reminders"):
            task, _ = assign_task(
                self.curator,
                self.participation,
                self.item,
                due_at=self.deadline,
            )
        return task

    def test_recovers_missed_schedule_and_repeated_run_is_safe(self):
        task = self.missed_assignment()
        self.assertFalse(Reminder.objects.exists())

        call_command(
            "reconcile_reminders",
            "--all",
            stdout=StringIO(),
        )
        first = Reminder.objects.get(task=task)

        call_command(
            "reconcile_reminders",
            "--all",
            stdout=StringIO(),
        )

        self.assertEqual(Reminder.objects.count(), 1)
        self.assertEqual(
            Reminder.objects.get(task=task).pk,
            first.pk,
        )

    def test_recovers_missed_cancellation(self):
        task = self.missed_assignment()

        call_command(
            "reconcile_reminders",
            "--task-id", str(task.pk),
            stdout=StringIO(),
        )

        # Имитируем изменение статуса без вызова пересчёта.
        task.status = TaskStatus.CONFIRMED
        task.save(update_fields=["status"])

        call_command(
            "reconcile_reminders",
            "--task-id", str(task.pk),
            stdout=StringIO(),
        )

        self.assertEqual(
            Reminder.objects.get(task=task).status,
            ReminderStatus.CANCELLED,
        )

    @override_settings(REMINDERS_PLANNING_ENABLED=False)
    def test_disabled_command_makes_no_schedule(self):
        self.missed_assignment()

        with self.assertRaises(CommandError):
            call_command(
                "reconcile_reminders",
                "--all",
                stdout=StringIO(),
            )

        self.assertFalse(Reminder.objects.exists())