from datetime import timedelta

from django.db import transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import User
from exchange.models import (
    ChecklistItem,
    ExchangeParticipation,
    ExchangeRoute,
    PersonalTask,
    Stage,
    University,
)
from exchange.services import (
    advance_stage,
    assign_task,
    change_route,
    complete_exchange,
    review_task,
    set_task_deadline,
    submit_task,
)
from reminders.models import Reminder, ReminderStatus


@override_settings(REMINDERS_PLANNING_ENABLED=True)
class ReminderIntegrationTests(TestCase):
    def setUp(self):
        self.curator = User.objects.create_user(
            email="d09-integration-curator@example.invalid",
            password=None,
            full_name="Test Curator",
            role=User.Role.CURATOR,
            is_approved=True,
            email_verified=True,
            notifications_enabled=True,
        )
        self.student = User.objects.create_user(
            email="d09-integration-student@example.invalid",
            password=None,
            full_name="Test Student",
            role=User.Role.STUDENT,
            is_approved=True,
            email_verified=True,
            notifications_enabled=True,
        )

        first = University.objects.create(name="Integration From")
        second = University.objects.create(name="Integration To")
        route = ExchangeRoute.objects.create(
            name="Integration Route",
            from_university=first,
            to_university=second,
        )
        self.participation = ExchangeParticipation.objects.create(
            student=self.student,
            curator=self.curator,
            route=route,
        )
        self.item = ChecklistItem.objects.create(
            route=route,
            stage=Stage.PREPARATION,
            title="Integration Task",
            display_order=1,
        )
        self.deadline = timezone.now() + timedelta(days=3)

    def test_real_task_lifecycle_updates_reminders(self):
        with self.captureOnCommitCallbacks(
            execute=True
        ) as callbacks:
            task, _ = assign_task(
                self.curator,
                self.participation,
                self.item,
                due_at=self.deadline,
            )
            self.assertFalse(Reminder.objects.exists())

        self.assertEqual(len(callbacks), 2)

        reminder = Reminder.objects.get(task=task)
        original_id = reminder.pk
        self.assertEqual(
            reminder.scheduled_at,
            self.deadline - timedelta(hours=24),
        )

        # Подача должна вызвать пересчёт, сохранив расписание.
        with self.captureOnCommitCallbacks(
            execute=True
        ) as callbacks:
            task = submit_task(self.student, task)

        self.assertEqual(len(callbacks), 2)
        reminder.refresh_from_db()
        self.assertEqual(
            reminder.status,
            ReminderStatus.SCHEDULED,
        )

        # Возврат на доработку не создаёт дубликат.
        with self.captureOnCommitCallbacks(execute=True):
            task = review_task(
                self.curator,
                task,
                approve=False,
                comment="Revise the result",
            )

        self.assertEqual(Reminder.objects.count(), 1)
        self.assertEqual(
            Reminder.objects.get(task=task).pk,
            original_id,
        )

        # Повторная подача также вызывает пересчёт.
        with self.captureOnCommitCallbacks(
            execute=True
        ) as callbacks:
            task = submit_task(
                self.student,
                task,
                comment="Revised result",
            )

        self.assertEqual(len(callbacks), 2)

        # Подтверждение отменяет ожидающее напоминание.
        with self.captureOnCommitCallbacks(execute=True):
            review_task(
                self.curator,
                task,
                approve=True,
            )

        reminder.refresh_from_db()
        self.assertEqual(
            reminder.status,
            ReminderStatus.CANCELLED,
        )
        self.assertEqual(Reminder.objects.count(), 1)

    def test_outer_transaction_rollback_creates_no_reminder(self):
        with self.captureOnCommitCallbacks(
            execute=True
        ) as callbacks:
            try:
                with transaction.atomic():
                    assign_task(
                        self.curator,
                        self.participation,
                        self.item,
                        due_at=self.deadline,
                    )
                    raise ValueError("rollback_test")
            except ValueError:
                pass

        self.assertEqual(len(callbacks), 0)
        self.assertFalse(PersonalTask.objects.exists())
        self.assertFalse(Reminder.objects.exists())
    def _assign_with_reminder(self):
        with self.captureOnCommitCallbacks(execute=True):
            task, _ = assign_task(
                self.curator,
                self.participation,
                self.item,
                due_at=self.deadline,
            )
        return task, Reminder.objects.get(task=task)

    def test_deadline_change_replaces_schedule(self):
        task, old = self._assign_with_reminder()
        new_deadline = self.deadline + timedelta(days=2)

        with self.captureOnCommitCallbacks(execute=True):
            set_task_deadline(
                self.curator,
                task,
                new_deadline,
            )

        old.refresh_from_db()
        self.assertEqual(
            old.status,
            ReminderStatus.CANCELLED,
        )

        current = Reminder.objects.get(
            task=task,
            status=ReminderStatus.SCHEDULED,
        )
        self.assertNotEqual(current.pk, old.pk)
        self.assertEqual(
            current.scheduled_at,
            new_deadline - timedelta(hours=24),
        )

    def test_stage_change_cancels_old_task_reminder(self):
        task, reminder = self._assign_with_reminder()

        with self.captureOnCommitCallbacks(execute=True):
            advance_stage(
                self.curator,
                self.participation,
            )

        task.refresh_from_db()
        reminder.refresh_from_db()

        self.assertTrue(task.is_archived)
        self.assertEqual(
            reminder.status,
            ReminderStatus.CANCELLED,
        )

    def test_route_change_cancels_old_task_reminder(self):
        task, reminder = self._assign_with_reminder()
        old_route = self.participation.route

        new_route = ExchangeRoute.objects.create(
            name="Integration Replacement Route",
            from_university=old_route.to_university,
            to_university=old_route.from_university,
        )

        with self.captureOnCommitCallbacks(execute=True):
            change_route(
                self.curator,
                self.participation,
                new_route,
            )

        task.refresh_from_db()
        reminder.refresh_from_db()

        self.assertTrue(task.is_archived)
        self.assertEqual(
            reminder.status,
            ReminderStatus.CANCELLED,
        )

    def test_completion_cancels_return_task_reminder(self):
        # Доходим до return через настоящие сервисы.
        with self.captureOnCommitCallbacks(execute=True):
            for _ in range(2):
                self.participation = advance_stage(
                    self.curator,
                    self.participation,
                )

        return_item = ChecklistItem.objects.create(
            route=self.participation.route,
            stage=Stage.RETURN,
            title="Integration Return Task",
            display_order=1,
        )

        with self.captureOnCommitCallbacks(execute=True):
            task, _ = assign_task(
                self.curator,
                self.participation,
                return_item,
                due_at=self.deadline,
            )

        reminder = Reminder.objects.get(task=task)

        with self.captureOnCommitCallbacks(execute=True):
            complete_exchange(
                self.curator,
                self.participation,
            )

        task.refresh_from_db()
        reminder.refresh_from_db()
        self.participation.refresh_from_db()

        self.assertTrue(self.participation.is_completed)
        self.assertTrue(task.is_archived)
        self.assertEqual(
            reminder.status,
            ReminderStatus.CANCELLED,
        )