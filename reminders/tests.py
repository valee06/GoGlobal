import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from django.db import IntegrityError, transaction
from django.test import SimpleTestCase, TestCase

from accounts.models import User
from exchange.models import (
    ChecklistItem,
    ExchangeParticipation,
    ExchangeRoute,
    PersonalTask,
    Stage,
    University,
)
from reminders.clocks import SystemClock
from reminders.models import Reminder, ReminderStatus
from reminders.outcomes import DeliveryOutcome, DeliveryResult


UTC = timezone.utc


class ReminderModelTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        curator = User.objects.create_user(
            email="d08-curator@example.invalid",
            password=None,
            full_name="D08 Curator",
            role=User.Role.CURATOR,
            is_approved=True,
        )
        student = User.objects.create_user(
            email="d08-student@example.invalid",
            password=None,
            full_name="D08 Student",
            role=User.Role.STUDENT,
            is_approved=True,
        )

        first = University.objects.create(name="D08 From")
        second = University.objects.create(name="D08 To")

        route = ExchangeRoute.objects.create(
            name="D08 Route",
            from_university=first,
            to_university=second,
        )
        participation = ExchangeParticipation.objects.create(
            student=student,
            curator=curator,
            route=route,
        )
        item = ChecklistItem.objects.create(
            route=route,
            stage=Stage.PREPARATION,
            title="D08 Task",
            display_order=1,
        )
        cls.task = PersonalTask.objects.create(
            participation=participation,
            item=item,
            assigned_by=curator,
        )
        cls.scheduled_at = datetime(
            2026, 12, 5, 9, 0, tzinfo=UTC
        )

    def create_reminder(self, **overrides):
        values = {
            "task": self.task,
            "scheduled_at": self.scheduled_at,
        }
        values.update(overrides)
        return Reminder.objects.create(**values)

    def test_default_state_is_scheduled(self):
        reminder = self.create_reminder()

        self.assertEqual(
            reminder.status, ReminderStatus.SCHEDULED
        )
        self.assertIsNone(reminder.sent_at)
        self.assertIsNone(reminder.attempt_id)
        self.assertIsNone(reminder.reserved_until)
        self.assertFalse(reminder.is_archived)

    def test_duplicate_task_and_time_rejected_by_database(self):
        self.create_reminder()

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self.create_reminder()

    def test_same_instant_in_another_timezone_is_duplicate(self):
        self.create_reminder()

        moscow = timezone(timedelta(hours=3))
        same_instant = self.scheduled_at.astimezone(moscow)

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self.create_reminder(
                    scheduled_at=same_instant
                )

    def test_different_time_for_same_task_is_allowed(self):
        self.create_reminder()
        self.create_reminder(
            scheduled_at=(
                self.scheduled_at + timedelta(days=1)
            )
        )
        self.assertEqual(
            Reminder.objects.filter(task=self.task).count(),
            2,
        )

    def test_sent_requires_timestamp(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self.create_reminder(
                    status=ReminderStatus.SENT,
                    sent_at=None,
                )

    def test_non_sent_cannot_have_sent_timestamp(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self.create_reminder(
                    status=ReminderStatus.DELIVERY_UNKNOWN,
                    sent_at=self.scheduled_at,
                )

    def test_invalid_status_rejected_by_database(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self.create_reminder(
                    status="unexpected_status"
                )

    def test_processing_requires_complete_reservation(self):
        invalid_reservations = [
            {},
            {"attempt_id": uuid.uuid4()},
            {
                "reserved_until": (
                    self.scheduled_at + timedelta(minutes=5)
                )
            },
        ]

        for values in invalid_reservations:
            with self.subTest(values=list(values)):
                with self.assertRaises(IntegrityError):
                    with transaction.atomic():
                        self.create_reminder(
                            status=ReminderStatus.PROCESSING,
                            **values,
                        )

    def test_sent_with_timestamp_is_valid(self):
        reminder = self.create_reminder(
            status=ReminderStatus.SENT,
            sent_at=self.scheduled_at,
        )
        reminder.refresh_from_db()

        self.assertEqual(
            reminder.sent_at, self.scheduled_at
        )

    def test_processing_with_reservation_is_valid(self):
        token = uuid.uuid4()

        reminder = self.create_reminder(
            status=ReminderStatus.PROCESSING,
            attempt_id=token,
            reserved_until=(
                self.scheduled_at + timedelta(minutes=5)
            ),
        )
        reminder.refresh_from_db()

        self.assertEqual(reminder.attempt_id, token)

    def test_attempt_identifier_cannot_be_reused(self):
        token = uuid.uuid4()
        self.create_reminder(attempt_id=token)

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                self.create_reminder(
                    scheduled_at=(
                        self.scheduled_at + timedelta(days=1)
                    ),
                    attempt_id=token,
                )


class DeliveryResultTests(SimpleTestCase):
    def test_all_three_outcomes_can_be_represented(self):
        cases = [
            (DeliveryOutcome.SENT, ""),
            (DeliveryOutcome.FAILED, "smtp_rejected"),
            (
                DeliveryOutcome.DELIVERY_UNKNOWN,
                "connection_lost_after_submission",
            ),
        ]

        for outcome, reason in cases:
            with self.subTest(outcome=outcome):
                result = DeliveryResult(outcome, reason)
                self.assertEqual(result.outcome, outcome)
                self.assertEqual(result.reason_code, reason)

    def test_failed_and_unknown_require_reason(self):
        for outcome in (
            DeliveryOutcome.FAILED,
            DeliveryOutcome.DELIVERY_UNKNOWN,
        ):
            with self.subTest(outcome=outcome):
                with self.assertRaises(ValueError):
                    DeliveryResult(outcome)

    def test_unsafe_reason_is_rejected(self):
        for reason in (
            "password=secret",
            "user@example.invalid",
            "SMTP error\nprivate response",
            "x" * 65,
        ):
            with self.subTest(reason=reason):
                with self.assertRaises(ValueError):
                    DeliveryResult(
                        DeliveryOutcome.FAILED,
                        reason,
                    )

    def test_plain_string_is_not_an_outcome_enum(self):
        with self.assertRaises(ValueError):
            DeliveryResult("sent")


class ClockTests(SimpleTestCase):
    def test_system_clock_can_be_replaced_without_waiting(self):
        fixed = datetime(2026, 12, 5, 9, 0, tzinfo=UTC)

        with patch(
            "reminders.clocks.timezone.now",
            return_value=fixed,
        ):
            self.assertEqual(SystemClock().now(), fixed)