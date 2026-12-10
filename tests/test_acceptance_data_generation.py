from tempfile import TemporaryDirectory
import csv
import json
import os
from datetime import datetime, timedelta
from pathlib import Path

from django.conf import settings
from django.core import mail, serializers
from django.test import TestCase
from django.utils import timezone

from accounts.models import (
    BuddyProfile,
    CuratorProfile,
    StudentProfile,
    User,
)
from exchange.models import (
    BuddyAssignment,
    ChecklistItem,
    ExchangeParticipation,
    ExchangeRoute,
    PersonalTask,
    Stage,
    University,
)
from reminders.models import Reminder, ReminderStatus
from reminders.planning import recalculate_task


class FixedClock:
    def __init__(self, value):
        self.value = value

    def now(self):
        return self.value


class D10DataPreparationTests(TestCase):
    def setUp(self):
        super().setUp()
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(self.settings(
            BASE_DIR=Path(directory),
            REMINDERS_PLANNING_ENABLED=False,
        ))

    def test_prepare_control_datasets(self):
        self.assertEqual(
            settings.EMAIL_BACKEND,
            "django.core.mail.backends.locmem.EmailBackend",
        )

        value = os.getenv("D10_BASE_TIME")
        anchor = (
            datetime.fromisoformat(value.replace("Z", "+00:00"))
            if value
            else timezone.now().replace(microsecond=0)
        )
        self.assertTrue(timezone.is_aware(anchor))

        clock = FixedClock(anchor)
        objects = []

        def user(label, role):
            record = User.objects.create_user(
                email=f"d10-{label}@example.invalid",
                password=None,
                full_name=f"D10 {label}",
                role=role,
                is_active=True,
                is_approved=True,
                email_verified=True,
            notifications_enabled=True,
                consent_version="synthetic-test",
                consented_at=anchor,
            )
            objects.append(record)
            return record

        curator = user("curator", User.Role.CURATOR)
        buddy = user("buddy", User.Role.BUDDY)

        objects.append(
            CuratorProfile.objects.create(user=curator)
        )
        objects.append(
            BuddyProfile.objects.create(user=buddy)
        )

        first = University.objects.create(
            name="D10 Sending University",
            timezone="Europe/Moscow",
        )
        second = University.objects.create(
            name="D10 Receiving University",
            timezone="Europe/Paris",
        )
        route = ExchangeRoute.objects.create(
            name="D10 Synthetic Route",
            from_university=first,
            to_university=second,
        )
        objects.extend([first, second, route])

        items = [
            ChecklistItem.objects.create(
                route=route,
                stage=Stage.STAY,
                title=f"D10 Item {i}",
                display_order=i,
            )
            for i in range(1, 11)
        ]
        objects.extend(items)

        for i in range(1, 11):
            student = user(
                f"student-{i:02d}",
                User.Role.STUDENT,
            )
            objects.append(
                StudentProfile.objects.create(
                    user=student,
                    curator=curator,
                )
            )

            participation = ExchangeParticipation.objects.create(
                student=student,
                curator=curator,
                route=route,
                current_stage=Stage.STAY,
            )
            objects.append(participation)

            objects.append(
                BuddyAssignment.objects.create(
                    participation=participation,
                    buddy=buddy,
                    assigned_by=curator,
                    assigned_at=anchor,
                )
            )

            for item in items:
                task = PersonalTask.objects.create(
                    participation=participation,
                    item=item,
                    assigned_by=buddy,
                    due_at=anchor + timedelta(hours=25),
                )
                reminder = recalculate_task(
                    task.pk,
                    channel_available=True,
                    clock=clock,
                )

                self.assertIsNotNone(reminder)
                self.assertEqual(
                    reminder.scheduled_at,
                    anchor + timedelta(hours=1),
                )
                objects.extend([task, reminder])

        self.assertEqual(PersonalTask.objects.count(), 100)
        self.assertEqual(Reminder.objects.count(), 100)
        self.assertEqual(
            Reminder.objects.filter(
                status=ReminderStatus.SCHEDULED
            ).count(),
            100,
        )
        self.assertEqual(User.objects.count(), 12)
        self.assertEqual(len(mail.outbox), 0)

        payload = serializers.serialize(
            "json",
            objects,
            indent=2,
        )
        self.assertEqual(
            sum(
                row["model"] == "reminders.reminder"
                for row in json.loads(payload)
            ),
            100,
        )

        output = Path(settings.BASE_DIR) / "testdata" / "acceptance"
        output.mkdir(parents=True, exist_ok=True)

        (output / "reminders_100.json").write_text(
            payload.rstrip("\r\n") + "\n",
            encoding="utf-8",
        )

        with (output / "questions_50.csv").open(
            "w",
            encoding="utf-8",
            newline="",
        ) as stream:
            writer = csv.writer(stream, lineterminator="\n")
            writer.writerow([
                "id",
                "route_id",
                "instruction_id",
                "source",
                "question",
                "expected_answer",
                "evidence",
                "status",
            ])
            for i in range(1, 51):
                writer.writerow([
                    f"Q{i:02d}",
                    "", "", "", "", "", "",
                    "needs_source",
                ])

        print(
            "Prepared temporary testdata/acceptance/reminders_100.json "
            "and questions_50.csv; "
            "no SMTP sending or NFR measurement performed."
        )