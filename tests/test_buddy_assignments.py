from unittest.mock import patch

from django.db import IntegrityError, transaction
from django.test import TestCase

from accounts.models import User
from exchange.models import (
    BuddyAssignment,
    ChecklistItem,
    ExchangeParticipation,
    ExchangeRoute,
    PersonalTask,
    Stage,
    TaskStatus,
    University,
)
from exchange.services import (
    PermissionDenied_,
    advance_stage,
    assign_buddy,
    review_task,
    submit_task,
    tasks_for_participation,
)


class IndependentD08BuddyTests(TestCase):
    def setUp(self):
        reminder_patch = patch(
            "exchange.services.recalculate_reminders"
        )
        reminder_patch.start()
        self.addCleanup(reminder_patch.stop)

        self.curator = self.user("curator", User.Role.CURATOR)
        self.student = self.user("student", User.Role.STUDENT)
        self.other_student = self.user(
            "other-student", User.Role.STUDENT
        )
        self.old_buddy = self.user("old-buddy", User.Role.BUDDY)
        self.new_buddy = self.user("new-buddy", User.Role.BUDDY)

        first = University.objects.create(name="D08 Buddy From")
        second = University.objects.create(name="D08 Buddy To")
        route = ExchangeRoute.objects.create(
            name="D08 Buddy Route",
            from_university=first,
            to_university=second,
        )

        self.participation = ExchangeParticipation.objects.create(
            student=self.student,
            curator=self.curator,
            route=route,
            current_stage=Stage.STAY,
        )
        self.other_participation = (
            ExchangeParticipation.objects.create(
                student=self.other_student,
                curator=self.curator,
                route=route,
                current_stage=Stage.STAY,
            )
        )
        self.item = ChecklistItem.objects.create(
            route=route,
            stage=Stage.STAY,
            title="D08 Buddy Task",
            display_order=1,
        )
        self.assignment = assign_buddy(
            self.curator,
            self.participation,
            self.old_buddy,
        )
        self.task = PersonalTask.objects.create(
            participation=self.participation,
            item=self.item,
            assigned_by=self.old_buddy,
        )

    def user(self, label, role):
        return User.objects.create_user(
            email=f"d08-{label}@example.invalid",
            password=None,
            full_name="D08 Synthetic User",
            role=role,
            is_approved=True,
            email_verified=True,
        )

    def test_replacement_preserves_history_and_one_active_assignment(self):
        replacement = assign_buddy(
            self.curator,
            self.participation,
            self.new_buddy,
        )

        self.assignment.refresh_from_db()

        self.assertIsNotNone(self.assignment.ended_at)
        self.assertIsNone(replacement.ended_at)
        self.assertEqual(
            replacement.assigned_by_id,
            self.curator.pk,
        )

        assignments = BuddyAssignment.objects.filter(
            participation=self.participation
        )
        self.assertEqual(assignments.count(), 2)
        self.assertEqual(
            assignments.filter(ended_at__isnull=True).count(),
            1,
        )
        self.assertEqual(
            assignments.get(ended_at__isnull=True).buddy_id,
            self.new_buddy.pk,
        )

    def test_database_rejects_second_active_assignment(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                BuddyAssignment.objects.create(
                    participation=self.participation,
                    buddy=self.new_buddy,
                    assigned_by=self.curator,
                )

        self.assertEqual(
            BuddyAssignment.objects.filter(
                participation=self.participation,
                ended_at__isnull=True,
            ).count(),
            1,
        )

    def test_repeated_assignment_is_idempotent(self):
        repeated = assign_buddy(
            self.curator,
            self.participation,
            self.old_buddy,
        )

        self.assertEqual(repeated.pk, self.assignment.pk)
        self.assertEqual(
            BuddyAssignment.objects.filter(
                participation=self.participation
            ).count(),
            1,
        )

    def test_buddy_cannot_access_another_student(self):
        foreign_task = PersonalTask.objects.create(
            participation=self.other_participation,
            item=self.item,
            assigned_by=self.curator,
        )
        foreign_task = submit_task(
            self.other_student,
            foreign_task,
        )

        with self.assertRaises(PermissionDenied_):
            list(
                tasks_for_participation(
                    self.old_buddy,
                    self.other_participation,
                )
            )

        with self.assertRaises(PermissionDenied_):
            review_task(
                self.old_buddy,
                foreign_task,
                approve=True,
            )

        foreign_task.refresh_from_db()
        self.assertEqual(
            foreign_task.status,
            TaskStatus.AWAITING_CONFIRMATION,
        )
        self.assertIsNone(foreign_task.reviewed_by_id)

    def test_old_form_rejected_after_buddy_replacement(self):
        stale_task = submit_task(
            self.student,
            self.task,
        )

        assign_buddy(
            self.curator,
            self.participation,
            self.new_buddy,
        )

        # Старый buddy отправляет уже открытую форму.
        with self.assertRaises(PermissionDenied_):
            review_task(
                self.old_buddy,
                stale_task,
                approve=True,
            )

        stale_task.refresh_from_db()
        self.assertEqual(
            stale_task.status,
            TaskStatus.AWAITING_CONFIRMATION,
        )
        self.assertIsNone(stale_task.reviewed_by_id)

        reviewed = review_task(
            self.new_buddy,
            stale_task,
            approve=True,
        )
        self.assertEqual(
            reviewed.reviewed_by_id,
            self.new_buddy.pk,
        )

    def test_historical_reviewer_survives_replacement_and_stage_change(self):
        submitted = submit_task(
            self.student,
            self.task,
        )
        reviewed = review_task(
            self.old_buddy,
            submitted,
            approve=True,
        )
        original_reviewed_at = reviewed.reviewed_at

        assign_buddy(
            self.curator,
            self.participation,
            self.new_buddy,
        )
        advance_stage(
            self.curator,
            self.participation,
        )

        reviewed.refresh_from_db()

        self.assertEqual(
            reviewed.status,
            TaskStatus.CONFIRMED,
        )
        self.assertEqual(
            reviewed.reviewed_by_id,
            self.old_buddy.pk,
        )
        self.assertEqual(
            reviewed.reviewed_at,
            original_reviewed_at,
        )
        self.assertTrue(reviewed.is_archived)