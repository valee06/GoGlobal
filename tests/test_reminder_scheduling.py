import unittest
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from reminders.scheduling import calculate_scheduled_at


UTC = timezone.utc


class SchedulingTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

    def test_deadline_more_than_day_away(self):
        due = self.now + timedelta(days=3)
        self.assertEqual(
            calculate_scheduled_at(due, now=self.now),
            due - timedelta(hours=24),
        )

    def test_short_deadline_is_immediately_eligible(self):
        due = self.now + timedelta(hours=2)
        self.assertEqual(
            calculate_scheduled_at(due, now=self.now),
            self.now,
        )

    def test_past_deadline_is_immediately_eligible(self):
        due = self.now - timedelta(days=1)
        self.assertEqual(
            calculate_scheduled_at(due, now=self.now),
            self.now,
        )

    def test_exactly_twenty_four_hours(self):
        due = self.now + timedelta(hours=24)
        self.assertEqual(
            calculate_scheduled_at(due, now=self.now),
            self.now,
        )

    def test_missing_deadline_does_not_schedule(self):
        self.assertIsNone(
            calculate_scheduled_at(None, now=self.now)
        )

    def test_timezone_representation_does_not_change_instant(self):
        due = self.now + timedelta(days=2)
        expected = calculate_scheduled_at(due, now=self.now)

        for zone in (
            ZoneInfo("Europe/Moscow"),
            ZoneInfo("Europe/Paris"),
        ):
            with self.subTest(zone=str(zone)):
                result = calculate_scheduled_at(
                    due.astimezone(zone),
                    now=self.now.astimezone(zone),
                )
                self.assertEqual(result, expected)
                self.assertIs(result.tzinfo, UTC)

    def test_twenty_four_hours_is_elapsed_time_across_dst(self):
        due = datetime(
            2027, 3, 28, 12, 0,
            tzinfo=ZoneInfo("Europe/Paris"),
        )
        now = datetime(2027, 3, 25, 12, 0, tzinfo=UTC)

        result = calculate_scheduled_at(due, now=now)

        self.assertEqual(
            due.astimezone(UTC) - result,
            timedelta(hours=24),
        )
        self.assertEqual(
            result,
            datetime(2027, 3, 27, 10, 0, tzinfo=UTC),
        )

    def test_naive_deadline_rejected(self):
        with self.assertRaisesRegex(
            ValueError, "aware_datetime_required"
        ):
            calculate_scheduled_at(
                datetime(2026, 12, 5),
                now=self.now,
            )

    def test_naive_clock_rejected(self):
        with self.assertRaisesRegex(
            ValueError, "aware_datetime_required"
        ):
            calculate_scheduled_at(
                self.now,
                now=datetime(2026, 12, 1),
            )

    def test_negative_lead_time_rejected(self):
        with self.assertRaisesRegex(
            ValueError, "invalid_lead_time"
        ):
            calculate_scheduled_at(
                self.now,
                now=self.now,
                lead_time=timedelta(seconds=-1),
            )

    def test_configurable_lead_time(self):
        due = self.now + timedelta(days=2)
        self.assertEqual(
            calculate_scheduled_at(
                due,
                now=self.now,
                lead_time=timedelta(hours=12),
            ),
            due - timedelta(hours=12),
        )


if __name__ == "__main__":
    unittest.main()