"""UI regression checks: read-only dashboard, scoped data, original endpoints."""
from datetime import timedelta
from django.core import mail
from django.test import TestCase, Client
from django.urls import reverse
from django.utils import timezone
from accounts.models import User, StudentProfile, Invitation, AuditEvent
from exchange.models import University, ExchangeRoute, ExchangeParticipation, ChecklistItem, PersonalTask, Stage, TaskStatus
from reminders.models import Reminder


class CuratorWorkspaceTests(TestCase):
    def setUp(self):
        self.curator = self.make_user("curator", "curator")
        self.other = self.make_user("other", "curator")
        self.student = self.make_user("student", "student")
        self.foreign = self.make_user("foreign", "student")
        self.buddy = self.make_user("buddy", "buddy")
        self.unverified = self.make_user("unverified", "student", email_verified=False)
        StudentProfile.objects.create(user=self.student, curator=self.curator)
        StudentProfile.objects.create(user=self.foreign, curator=self.other)
        StudentProfile.objects.create(user=self.unverified, curator=self.curator)
        a = University.objects.create(name="From")
        b = University.objects.create(name="To")
        route = ExchangeRoute.objects.create(name="Test route", from_university=a, to_university=b)
        self.p = ExchangeParticipation.objects.create(student=self.student, curator=self.curator, route=route)
        self.foreign_p = ExchangeParticipation.objects.create(student=self.foreign, curator=self.other, route=route)
        self.item = ChecklistItem.objects.create(route=route, title="Passport review", stage=Stage.PREPARATION)
        self.stay_item = ChecklistItem.objects.create(route=route, title="Buddy review", stage=Stage.STAY)
        self.task = PersonalTask.objects.create(participation=self.p, item=self.item, assigned_by=self.curator, status=TaskStatus.AWAITING_CONFIRMATION, submitted_at=timezone.now(), due_at=timezone.now()+timedelta(days=3))
        self.foreign_task = PersonalTask.objects.create(participation=self.foreign_p, item=self.item, assigned_by=self.other, status=TaskStatus.AWAITING_CONFIRMATION, submitted_at=timezone.now(), due_at=self.task.due_at)
        self.reminder = Reminder.objects.create(task=self.task, scheduled_at=self.task.due_at-timedelta(hours=24), source_due_at=self.task.due_at)
        Reminder.objects.create(task=self.foreign_task, scheduled_at=self.task.due_at-timedelta(hours=24), source_due_at=self.task.due_at)
        self.client.force_login(self.curator)

    def make_user(self, name, role, **overrides):
        fields = {"role": role, "full_name": name.title(), "is_approved": True, "email_verified": True}
        fields.update(overrides)
        return User.objects.create_user(name+"@example.invalid", password="Passw0rd!", **fields)

    def test_home_defaults_to_real_student_table_and_keeps_actions(self):
        response = self.client.get(reverse("home"))
        self.assertContains(response, 'class="curator-students-table"')
        self.assertContains(response, self.student.email)
        self.assertNotContains(response, self.foreign.email)
        self.assertNotContains(response, self.unverified.email)
        for name in ["participation_edit", "participation_tasks", "assign_buddy", "participation_advance_confirm"]:
            self.assertContains(response, reverse("exchange:"+name, args=[self.p.pk]))
        self.assertEqual(response.context["curator_ui"]["review_count"], 1)

    def test_student_list_remains_equivalent_and_no_participation_can_be_created(self):
        new = self.make_user("no-exchange", "student")
        StudentProfile.objects.create(user=new, curator=self.curator)
        response = self.client.get(reverse("exchange:student_list"))
        self.assertContains(response, reverse("exchange:participation_create", args=[new.pk]))
        self.assertContains(response, self.student.email)
        self.assertNotContains(response, self.foreign.email)

    def test_every_section_in_both_languages_and_no_writes(self):
        counts = (PersonalTask.objects.count(), Invitation.objects.count(), AuditEvent.objects.count(), Reminder.objects.count())
        for language in ("ru", "en"):
            for section in ("students", "exchange", "notifications", "help", "settings"):
                response = self.client.get(reverse("home"), {"section":section,"lang":language})
                self.assertEqual(response.status_code, 200, (language, section))
                self.assertContains(response, 'class="curator-sidebar"')
        self.assertEqual(counts, (PersonalTask.objects.count(), Invitation.objects.count(), AuditEvent.objects.count(), Reminder.objects.count()))
        self.assertEqual(len(mail.outbox), 0)

    def test_review_count_matches_existing_queue_and_excludes_buddy_stage(self):
        PersonalTask.objects.create(participation=self.p, item=self.stay_item, assigned_by=self.curator, status=TaskStatus.AWAITING_CONFIRMATION)
        home = self.client.get(reverse("home"))
        queue = self.client.get(reverse("exchange:task_review_queue"))
        self.assertEqual(home.context["curator_ui"]["review_count"], len(queue.context["tasks"]))
        self.assertEqual(home.context["curator_ui"]["review_count"], 1)

    def test_reminders_scoped_to_curator_and_current_deadline(self):
        Reminder.objects.create(task=self.task, scheduled_at=self.task.due_at, source_due_at=self.task.due_at-timedelta(days=1))
        response = self.client.get(reverse("home"), {"section":"notifications","tab":"reminders","lang":"en"})
        self.assertContains(response, 'scheduled for')
        self.assertEqual(response.context["curator_ui"]["reminder_count"], 1)
        self.assertNotContains(response, self.foreign.email)

    def test_invitations_preserve_create_revoke_and_foreign_protection(self):
        url = reverse("auth:invitations")
        self.assertContains(self.client.get(url), 'name="action" value="create"')
        self.client.post(url, {"action":"create"})
        invitation = Invitation.objects.get(curator=self.curator)
        self.assertContains(self.client.get(url), invitation.code)
        self.client.post(url, {"action":"revoke","invitation_id":invitation.pk})
        invitation.refresh_from_db()
        self.assertTrue(invitation.is_revoked)
        foreign = Invitation.objects.create(code="FOREIGN-DEMO",curator=self.other,expires_at=timezone.now()+timedelta(days=7))
        self.client.post(url, {"action":"revoke","invitation_id":foreign.pk})
        foreign.refresh_from_db()
        self.assertFalse(foreign.is_revoked)

    def test_settings_uses_existing_post_validation(self):
        home = self.client.get(reverse("home"), {"section":"settings"})
        self.assertContains(home, reverse("auth:notification_preferences"))
        self.assertContains(home, reverse("consent_revoke"))
        bad = self.client.post(reverse("auth:notification_preferences"), {"notification_channel":"email","notification_address":"invalid-email"})
        self.assertEqual(bad.status_code, 200)
        self.assertContains(bad, 'error-bubble')
        self.assertContains(bad, 'class="curator-sidebar"')
        self.curator.refresh_from_db()
        self.assertEqual(self.curator.notification_address, "")

    def test_existing_foreign_permissions_and_csrf_are_preserved(self):
        self.assertEqual(self.client.get(reverse("exchange:participation_tasks",args=[self.foreign_p.pk])).status_code,403)
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.curator)
        self.assertEqual(strict.post(reverse("auth:invitations"),{"action":"create"}).status_code,403)

    def test_other_roles_and_unapproved_curator_keep_legacy_layout(self):
        for user in (self.student, self.buddy, self.make_user("pending", "curator", is_approved=False)):
            self.client.force_login(user)
            self.assertNotContains(self.client.get(reverse("home")), 'class="curator-sidebar"')
        self.client.logout()
        self.assertNotContains(self.client.get(reverse("welcome")), 'class="curator-sidebar"')

    def test_unknown_section_is_safe_and_all_templates_compile(self):
        self.assertEqual(self.client.get(reverse("home"), {"section":"../../etc/passwd"}).status_code,200)
        from pathlib import Path
        from django.template.loader import get_template
        for base in (Path("accounts/templates"), Path("exchange/templates")):
            for path in base.rglob("*.html"):
                get_template(str(path.relative_to(base)))

    def test_empty_assignment_shows_original_errors_without_creating_tasks(self):
        count = PersonalTask.objects.count()
        response = self.client.post(reverse("exchange:task_assign", args=[self.p.pk]), {})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].errors)
        self.assertContains(response, "error-bubble")
        self.assertContains(response, 'class="curator-sidebar"')
        self.assertEqual(PersonalTask.objects.count(), count)

    def test_empty_students_state_and_escaping(self):
        self.client.force_login(self.make_user("empty-curator", "curator"))
        response = self.client.get(reverse("home"))
        self.assertContains(response, "Студентов пока нет")
        self.assertContains(response, reverse("auth:invitations"))
        self.client.force_login(self.curator)
        self.student.full_name = "<script>alert(1)</script>"
        self.student.save(update_fields=["full_name"])
        response = self.client.get(reverse("home"))
        self.assertNotContains(response, "<script>alert(1)</script>")
        self.assertContains(response, "&lt;script&gt;alert(1)&lt;/script&gt;")
