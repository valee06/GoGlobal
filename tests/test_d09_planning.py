import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from django.test import TestCase

from accounts.models import User
from exchange.models import (
    ChecklistItem,
    ExchangeParticipation,
    ExchangeRoute,
    PersonalTask,
    Stage,
    TaskStatus,
    University,
)
from reminders.models import Reminder, ReminderStatus
from reminders.planning import recalculate_task


UTC = timezone.utc


class FixedClock:
    def __init__(self, value):
        self.value = value

    def now(self):
        return self.value


class PlanningTests(TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
        self.clock = FixedClock(self.now)

        self.curator = User.objects.create_user(
            email="d09-curator@example.invalid",
            password=None,
            full_name="D09 Curator",
            role=User.Role.CURATOR,
            is_approved=True,
            email_verified=True,
        )
        self.student = User.objects.create_user(
            email="d09-student@example.invalid",
            password=None,
            full_name="D09 Student",
            role=User.Role.STUDENT,
            is_approved=True,
            email_verified=True,
        )
        first = University.objects.create(name="D09 From")
        second = University.objects.create(name="D09 To")
        route = ExchangeRoute.objects.create(
            name="D09 Route",
            from_university=first,
            to_university=second,
        )
        self.participation = ExchangeParticipation.objects.create(
            student=self.student,
            curator=self.curator,
            route=route,
        )
        item = ChecklistItem.objects.create(
            route=route,
            stage=Stage.PREPARATION,
            title="D09 Task",
            display_order=1,
        )
        self.task = PersonalTask.objects.create(
            participation=self.participation,
            item=item,
            assigned_by=self.curator,
            due_at=self.now + timedelta(days=3),
        )

    def recalculate(self, channel_available=True):
        return recalculate_task(
            self.task.pk,
            channel_available=channel_available,
            clock=self.clock,
        )

    def change_task(self, **values):
        for name, value in values.items():
            setattr(self.task, name, value)
        self.task.save(update_fields=list(values))

    def test_creates_schedule_twenty_four_hours_before_deadline(self):
        reminder = self.recalculate()

        self.assertEqual(
            reminder.scheduled_at,
            self.task.due_at - timedelta(hours=24),
        )
        self.assertEqual(
            reminder.source_due_at,
            self.task.due_at,
        )
        self.assertEqual(
            reminder.status,
            ReminderStatus.SCHEDULED,
        )

    def test_repeated_call_does_not_duplicate(self):
        first = self.recalculate()
        self.clock.value += timedelta(minutes=10)
        second = self.recalculate()

        self.assertEqual(first.pk, second.pk)
        self.assertEqual(Reminder.objects.count(), 1)

    def test_overdue_deadline_does_not_create_new_now_each_time(self):
        self.change_task(
            due_at=self.now - timedelta(days=1)
        )
        first = self.recalculate()

        self.assertEqual(first.scheduled_at, self.now)

        self.clock.value += timedelta(hours=1)
        second = self.recalculate()

        self.assertEqual(first.pk, second.pk)
        self.assertEqual(second.scheduled_at, self.now)
        self.assertEqual(Reminder.objects.count(), 1)

    def test_deadline_change_cancels_old_schedule(self):
        old = self.recalculate()
        new_deadline = self.task.due_at + timedelta(days=2)
        self.change_task(due_at=new_deadline)

        new = self.recalculate()
        old.refresh_from_db()

        self.assertEqual(old.status, ReminderStatus.CANCELLED)
        self.assertNotEqual(old.pk, new.pk)
        self.assertEqual(
            new.scheduled_at,
            new_deadline - timedelta(hours=24),
        )
        self.assertEqual(new.source_due_at, new_deadline)

    def test_missing_deadline_cancels_schedule(self):
        reminder = self.recalculate()
        self.change_task(due_at=None)

        self.assertIsNone(self.recalculate())
        reminder.refresh_from_db()

        self.assertEqual(
            reminder.status,
            ReminderStatus.CANCELLED,
        )

    def test_archived_task_cancels_schedule(self):
        reminder = self.recalculate()
        self.change_task(is_archived=True)

        self.assertIsNone(self.recalculate())
        reminder.refresh_from_db()

        self.assertEqual(
            reminder.status,
            ReminderStatus.CANCELLED,
        )

    def test_completed_exchange_cancels_schedule(self):
        reminder = self.recalculate()
        self.participation.is_completed = True
        self.participation.save(update_fields=["is_completed"])

        self.assertIsNone(self.recalculate())
        reminder.refresh_from_db()

        self.assertEqual(
            reminder.status,
            ReminderStatus.CANCELLED,
        )

    def test_stage_change_cancels_old_stage_schedule(self):
        reminder = self.recalculate()
        self.participation.current_stage = Stage.STAY
        self.participation.save(update_fields=["current_stage"])

        self.assertIsNone(self.recalculate())
        reminder.refresh_from_db()

        self.assertEqual(
            reminder.status,
            ReminderStatus.CANCELLED,
        )

    def test_awaiting_pauses_and_revision_reuses_schedule(self):
        reminder = self.recalculate()
        self.change_task(
            status=TaskStatus.AWAITING_CONFIRMATION
        )

        self.assertIsNone(self.recalculate())
        reminder.refresh_from_db()
        self.assertEqual(
            reminder.status,
            ReminderStatus.SCHEDULED,
        )

        self.change_task(status=TaskStatus.NEEDS_REVISION)
        resumed = self.recalculate()

        self.assertEqual(resumed.pk, reminder.pk)
        self.assertEqual(Reminder.objects.count(), 1)

    def test_confirmed_task_cancels_schedule(self):
        reminder = self.recalculate()
        self.change_task(status=TaskStatus.CONFIRMED)

        self.assertIsNone(self.recalculate())
        reminder.refresh_from_db()

        self.assertEqual(
            reminder.status,
            ReminderStatus.CANCELLED,
        )

    def test_terminal_outcomes_are_not_automatically_retried(self):
        for status in (
            ReminderStatus.SENT,
            ReminderStatus.FAILED,
            ReminderStatus.DELIVERY_UNKNOWN,
        ):
            with self.subTest(status=status):
                reminder = self.recalculate()
                self.clock.value = reminder.scheduled_at

                reminder.status = status
                reminder.sent_at = (
                    self.clock.now()
                    if status == ReminderStatus.SENT
                    else None
                )
                reminder.attempt_id = uuid.uuid4()
                reminder.reason_code = (
                    "" if status == ReminderStatus.SENT
                    else "test_outcome"
                )
                reminder.save()

                self.clock.value += timedelta(minutes=1)
                self.assertIsNone(self.recalculate())

                reminder.refresh_from_db()
                self.assertEqual(reminder.status, status)
                self.assertEqual(Reminder.objects.count(), 1)

                # Удаляем только записи этого тестового сценария.
                Reminder.objects.all().delete()
                self.clock.value = self.now

    def test_expired_processing_is_not_reset(self):
        reminder = self.recalculate()
        reminder.status = ReminderStatus.PROCESSING
        reminder.attempt_id = uuid.uuid4()
        reminder.reserved_until = self.now + timedelta(minutes=5)
        reminder.save()

        self.clock.value = self.now + timedelta(minutes=10)
        self.assertIsNone(self.recalculate())

        reminder.refresh_from_db()
        self.assertEqual(
            reminder.status,
            ReminderStatus.PROCESSING,
        )
        self.assertEqual(Reminder.objects.count(), 1)

    def test_unavailable_channel_cancels_schedule(self):
        reminder = self.recalculate()

        self.assertIsNone(
            self.recalculate(channel_available=False)
        )
        reminder.refresh_from_db()

        self.assertEqual(
            reminder.status,
            ReminderStatus.CANCELLED,
        )

    def test_unverified_email_does_not_schedule(self):
        self.student.email_verified = False
        self.student.save(update_fields=["email_verified"])

        self.assertIsNone(self.recalculate())
        self.assertFalse(Reminder.objects.exists())

    def test_creation_failure_rolls_back_old_schedule_cancellation(self):
        old = self.recalculate()
        self.change_task(
            due_at=self.task.due_at + timedelta(days=2)
        )

        with patch(
            "reminders.planning.Reminder.objects.get_or_create",
            side_effect=RuntimeError("test_database_failure"),
        ):
            with self.assertRaises(RuntimeError):
                self.recalculate()

        old.refresh_from_db()
        self.assertEqual(
            old.status,
            ReminderStatus.SCHEDULED,
        )
        self.assertEqual(Reminder.objects.count(), 1)