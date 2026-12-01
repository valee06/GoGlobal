from unittest.mock import patch

from django.db import transaction
from django.test import TestCase, override_settings

from reminders.services import recalculate_reminders


@override_settings(REMINDERS_PLANNING_ENABLED=True)
class RecalculationApiTests(TestCase):
    @patch(
        "reminders.services.recalculate_task",
        return_value=None,
    )
    def test_runs_after_commit(self, calculate):
        with self.captureOnCommitCallbacks(
            execute=True
        ) as callbacks:
            recalculate_reminders(123)
            calculate.assert_not_called()

        self.assertEqual(len(callbacks), 1)
        calculate.assert_called_once_with(
            123,
            channel_available=True,
            clock=None,
        )

    @patch(
        "reminders.services.recalculate_task",
        return_value=None,
    )
    def test_rollback_discards_callback(self, calculate):
        with self.captureOnCommitCallbacks(
            execute=True
        ) as callbacks:
            try:
                with transaction.atomic():
                    recalculate_reminders(123)
                    raise ValueError("rollback_test")
            except ValueError:
                pass

        self.assertEqual(len(callbacks), 0)
        calculate.assert_not_called()

    @override_settings(REMINDERS_PLANNING_ENABLED=False)
    @patch("reminders.services.recalculate_task")
    def test_disabled_does_not_schedule_callback(self, calculate):
        with self.captureOnCommitCallbacks(
            execute=True
        ) as callbacks:
            recalculate_reminders(123)

        self.assertEqual(len(callbacks), 0)
        calculate.assert_not_called()

    @patch(
        "reminders.services.recalculate_task",
        side_effect=RuntimeError("private_smtp_password"),
    )
    def test_failure_logged_without_private_message(self, calculate):
        with self.assertLogs(
            "reminders.services",
            level="ERROR",
        ) as logs:
            with self.captureOnCommitCallbacks(execute=True):
                recalculate_reminders(123)

        calculate.assert_called_once()

        output = "\n".join(logs.output)
        self.assertIn(
            "reminder.recalculation_failed",
            output,
        )
        self.assertNotIn(
            "private_smtp_password",
            output,
        )