import csv
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.core import mail
from django.core.management import call_command
from django.db import connection
from django.test import TestCase

from accounts.models import User
from exchange.models import PersonalTask
from reminders.models import Reminder, ReminderStatus
from reminders.planning import recalculate_task


class FixedClock:
    def __init__(self, value):
        self.value = value

    def now(self):
        return self.value


class D10FixtureTests(TestCase):
    def test_fixture_loads_and_recalculation_preserves_hundred_records(self):
        self.assertEqual(
            connection.settings_dict["NAME"],
            "test_goglobal_acceptance",
        )
        self.assertEqual(
            settings.EMAIL_BACKEND,
            "django.core.mail.backends.locmem.EmailBackend",
        )

        directory = Path(settings.BASE_DIR) / "testdata" / "acceptance"
        fixture = directory / "reminders_100.json"
        self.assertTrue(fixture.is_file())

        call_command(
            "loaddata",
            str(fixture),
            verbosity=0,
        )

        self.assertEqual(User.objects.count(), 12)
        self.assertEqual(PersonalTask.objects.count(), 100)
        self.assertEqual(Reminder.objects.count(), 100)

        for user in User.objects.all():
            self.assertTrue(
                user.email.endswith("@example.invalid")
            )
            self.assertFalse(user.has_usable_password())

        original_ids = set(
            Reminder.objects.values_list("pk", flat=True)
        )
        first = Reminder.objects.order_by("pk").first()

        # Используем часы исходного набора, независимо от даты запуска.
        clock = FixedClock(
            first.scheduled_at - timedelta(hours=1)
        )

        for task_id in PersonalTask.objects.values_list(
            "pk", flat=True
        ):
            reminder = recalculate_task(
                task_id,
                channel_available=True,
                clock=clock,
            )
            self.assertIsNotNone(reminder)

        self.assertEqual(
            set(Reminder.objects.values_list("pk", flat=True)),
            original_ids,
        )
        self.assertEqual(
            Reminder.objects.filter(
                status=ReminderStatus.SCHEDULED
            ).count(),
            100,
        )
        self.assertEqual(len(mail.outbox), 0)

        with (directory / "questions_50.csv").open(
            encoding="utf-8",
            newline="",
        ) as stream:
            questions = list(csv.DictReader(stream))

        self.assertEqual(len(questions), 50)
        self.assertEqual(
            len({row["id"] for row in questions}),
            50,
        )
        self.assertTrue(
            all(
                row["status"] == "needs_source"
                for row in questions
            )
        )