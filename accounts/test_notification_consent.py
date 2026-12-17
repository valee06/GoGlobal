from unittest.mock import patch
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils.translation import override
from accounts.models import User
from accounts.notification_preferences import NotificationPreferencesForm, save_notification_preferences
from accounts.forms import StudentProfileForm
from accounts.emails import send_code_email, MailResult


class NotificationConsentTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("consent@example.invalid", "pass", role="student", full_name="Test Student", email_verified=True, is_approved=True)

    def data(self, enabled):
        return {"notification_channel": "email", "notification_address": "", "notifications_enabled": enabled}

    def test_default_is_opt_out_for_every_role(self):
        for role in User.Role.values:
            user = User.objects.create_user(role + "@example.invalid", role=role, email_verified=True, is_approved=True)
            self.assertFalse(user.can_receive_notifications)

    def test_enable_repeat_disable_and_audit(self):
        with self.captureOnCommitCallbacks(execute=True), patch("accounts.services.recalculate_student_reminders") as recalc:
            self.assertTrue(save_notification_preferences(self.user, self.data(True)))
            self.user.refresh_from_db()
            first = self.user.notifications_consented_at
            self.assertTrue(self.user.can_receive_notifications)
            self.assertTrue(save_notification_preferences(self.user, self.data(True)))
            self.user.refresh_from_db()
            self.assertEqual(first, self.user.notifications_consented_at)
            self.assertTrue(save_notification_preferences(self.user, self.data(False)))
        self.user.refresh_from_db()
        self.assertFalse(self.user.can_receive_notifications)
        self.assertIsNotNone(self.user.notifications_revoked_at)
        self.assertEqual(recalc.call_count, 2)

    def test_stale_user_cannot_reenable_after_anonymization(self):
        User.objects.filter(pk=self.user.pk).update(is_active=False, anonymized_at=__import__('django.utils.timezone', fromlist=['now']).now())
        self.assertFalse(save_notification_preferences(self.user, self.data(True)))

    def test_form_optional_and_only_email(self):
        form = NotificationPreferencesForm({"notification_channel": "email", "notification_address": ""})
        self.assertTrue(form.is_valid())
        self.assertFalse(form.cleaned_data["notifications_enabled"])
        self.assertFalse(NotificationPreferencesForm({"notification_channel": "telegram"}).is_valid())
        form = StudentProfileForm({"full_name": "Test Student", "notification_channel": "email", "notification_address": "", "notification_timezone": ""})
        self.assertTrue(form.is_valid())

    def test_page_available_to_all_roles_and_saves(self):
        url = reverse("auth:notification_preferences")
        for role in User.Role.values:
            self.user.role = role
            self.user.save(update_fields=["role"])
            self.client.force_login(self.user)
            if role == User.Role.STUDENT:
                self.assertRedirects(self.client.get(url), reverse("profile_student") + "?lang=ru")
            else:
                self.assertEqual(self.client.get(url).status_code, 200)
        response = self.client.post(url, {"notification_channel": "email", "notifications_enabled": "on"})
        self.assertEqual(response.status_code, 302)
        self.user.refresh_from_db()
        self.assertTrue(self.user.notifications_enabled)

    def test_english_checkbox(self):
        with override("en"):
            self.assertIn("I agree", str(NotificationPreferencesForm()["notifications_enabled"].label))

    @patch("accounts.emails.send_email", return_value=MailResult.ACCEPTED)
    def test_authentication_email_does_not_require_notification_consent(self, send):
        self.assertEqual(send_code_email(self.user.email, "123456", "email_verify"), MailResult.ACCEPTED)
        send.assert_called_once()


from datetime import timedelta
from django.utils import timezone
from exchange.models import University, ExchangeRoute, ExchangeParticipation, ChecklistItem, PersonalTask, TaskStatus
from reminders.models import Reminder, ReminderStatus
from reminders.planning import recalculate_task
from reminders.services import send_due_reminder
from exchange.notifications import send_task_assigned, send_task_submitted, send_task_reviewed, send_participation_changed
from exchange.services import set_task_deadline
from django.test import TransactionTestCase


class NotificationDeliveryConsentTests(TransactionTestCase):
    def setUp(self):
        self.student = User.objects.create_user("student@example.invalid", role="student", full_name="Student", is_approved=True, email_verified=True)
        self.curator = User.objects.create_user("curator@example.invalid", role="curator", is_approved=True, email_verified=True)
        university = University.objects.create(name="Test University")
        route = ExchangeRoute.objects.create(name="Test route", from_university=university, to_university=University.objects.create(name="Other University"))
        self.p = ExchangeParticipation.objects.create(student=self.student, curator=self.curator, route=route)
        item = ChecklistItem.objects.create(route=route, stage=1, title="Test task")
        self.task = PersonalTask.objects.create(participation=self.p, item=item, assigned_by=self.curator, due_at=timezone.now()+timedelta(hours=2))

    def enable(self, user):
        save_notification_preferences(user, {"notification_channel": "email", "notification_address": "", "notifications_enabled": True})
        user.refresh_from_db()

    @patch("exchange.notifications.send_email", return_value=MailResult.ACCEPTED)
    def test_assignment_and_review_require_student_opt_in(self, send):
        send_task_assigned(self.task.pk)
        self.assertFalse(send.called)
        self.enable(self.student)
        send_task_assigned(self.task.pk)
        self.assertEqual(send.call_count, 1)
        self.task.status = TaskStatus.CONFIRMED
        self.task.reviewed_at = timezone.now()
        self.task.save()
        send_task_reviewed(self.task.pk, self.task.reviewed_at)
        self.assertEqual(send.call_count, 2)
        save_notification_preferences(self.student, {"notification_channel": "email", "notification_address": "", "notifications_enabled": False})
        send_task_reviewed(self.task.pk, self.task.reviewed_at)
        self.assertEqual(send.call_count, 2)

    @patch("exchange.notifications.send_email", return_value=MailResult.ACCEPTED)
    def test_submission_uses_reviewer_consent_and_delivery_address(self, send):
        self.task.status = TaskStatus.AWAITING_CONFIRMATION
        self.task.submitted_at = timezone.now()
        self.task.save()
        send_task_submitted(self.task.pk, self.task.submitted_at)
        self.assertFalse(send.called)
        save_notification_preferences(self.curator, {"notification_channel": "email", "notification_address": "review@example.invalid", "notifications_enabled": True})
        send_task_submitted(self.task.pk, self.task.submitted_at)
        self.assertEqual(send.call_args.args[0], "review@example.invalid")

    @patch("exchange.notifications.send_email", return_value=MailResult.ACCEPTED)
    def test_exchange_update_requires_consent(self, send):
        send_participation_changed(self.p.pk, event="stage", expected=1, previous=2)
        self.assertFalse(send.called)
        self.enable(self.student)
        send_participation_changed(self.p.pk, event="stage", expected=1, previous=2)
        send.assert_called_once()

    @patch("accounts.emails.send_email", return_value=MailResult.ACCEPTED)
    def test_deadline_change_opt_out_is_not_a_mail_failure(self, send):
        from accounts.models import AuditEvent
        set_task_deadline(self.curator, self.task, timezone.now()+timedelta(hours=3))
        self.assertFalse(send.called)
        self.assertFalse(AuditEvent.objects.filter(operation="deadline.change", result="error").exists())
        self.enable(self.student)
        set_task_deadline(self.curator, self.task, timezone.now()+timedelta(hours=4))
        send.assert_called_once()

    @override_settings(REMINDERS_PLANNING_ENABLED=True)
    def test_revocation_cancels_scheduled_and_worker_does_not_send(self):
        from django.core import mail
        self.assertIsNone(recalculate_task(self.task.pk, channel_available=True))
        self.enable(self.student)
        reminder = Reminder.objects.get(task=self.task)
        self.assertEqual(reminder.status, ReminderStatus.SCHEDULED)
        save_notification_preferences(self.student, {"notification_channel": "email", "notification_address": "", "notifications_enabled": False})
        reminder.refresh_from_db()
        self.assertEqual(reminder.status, ReminderStatus.CANCELLED)
        self.assertFalse(send_due_reminder(reminder.pk))
        self.assertEqual(len(mail.outbox), 0)

    def test_student_profile_checkbox_saved_and_optional(self):
        from django.test import Client
        client = Client()
        client.force_login(self.student)
        data = {"full_name": "Student", "notification_channel": "email", "notification_address": "", "notification_timezone": "", "notifications_enabled": "on"}
        self.assertEqual(client.post(reverse("profile_student"), data).status_code, 302)
        self.student.refresh_from_db()
        self.assertTrue(self.student.notifications_enabled)
        data.pop("notifications_enabled")
        self.assertEqual(client.post(reverse("profile_student"), data).status_code, 302)
        self.student.refresh_from_db()
        self.assertFalse(self.student.notifications_enabled)
