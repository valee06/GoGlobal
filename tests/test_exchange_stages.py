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
from exchange.services import (
    PermissionDenied_,
    advance_stage,
    assign_buddy,
    assign_task,
    review_task,
    stage_progress,
    submit_task,
    tasks_for_participation,
)


class IndependentD09StageTests(TestCase):
    def setUp(self):
        reminder_patch = patch(
            "exchange.services.recalculate_reminders"
        )
        reminder_patch.start()
        self.addCleanup(reminder_patch.stop)

        self.curator = self.user("curator", User.Role.CURATOR)
        self.student = self.user("student", User.Role.STUDENT)
        self.buddy = self.user("buddy", User.Role.BUDDY)

        first = University.objects.create(name="D09 Stage From")
        second = University.objects.create(name="D09 Stage To")
        route = ExchangeRoute.objects.create(
            name="D09 Stage Route",
            from_university=first,
            to_university=second,
        )
        self.participation = ExchangeParticipation.objects.create(
            student=self.student,
            curator=self.curator,
            route=route,
        )

        self.old_tasks = []
        for order in (1, 2):
            item = ChecklistItem.objects.create(
                route=route,
                stage=Stage.PREPARATION,
                title=f"D09 Preparation {order}",
                display_order=order,
            )
            task, _ = assign_task(
                self.curator,
                self.participation,
                item,
            )
            self.old_tasks.append(task)

        submitted = submit_task(
            self.student,
            self.old_tasks[0],
        )
        review_task(self.curator, submitted, approve=True)

        self.stay_item = ChecklistItem.objects.create(
            route=route,
            stage=Stage.STAY,
            title="D09 Stay Task",
            display_order=1,
        )
        assign_buddy(
            self.curator,
            self.participation,
            self.buddy,
        )

    def user(self, label, role):
        return User.objects.create_user(
            email=f"d09-stage-{label}@example.invalid",
            password=None,
            full_name="D09 Synthetic User",
            role=role,
            is_approved=True,
            email_verified=True,
        )

    def move_to_stay_and_assign_task(self):
        self.participation = advance_stage(
            self.curator,
            self.participation,
        )
        task, _ = assign_task(
            self.buddy,
            self.participation,
            self.stay_item,
        )
        return task

    def test_old_tasks_archived_and_excluded_from_current_lists(self):
        current_task = self.move_to_stay_and_assign_task()

        for old in self.old_tasks:
            old.refresh_from_db()
            self.assertTrue(old.is_archived)

        for actor in (
            self.student,
            self.buddy,
            self.curator,
        ):
            with self.subTest(role=actor.role):
                visible_ids = set(
                    tasks_for_participation(
                        actor,
                        self.participation,
                    ).values_list("pk", flat=True)
                )
                self.assertEqual(
                    visible_ids,
                    {current_task.pk},
                )

        # Архивирование не удаляет историю.
        self.assertEqual(
            PersonalTask.objects.filter(
                participation=self.participation
            ).count(),
            3,
        )

    def test_previous_stage_statistics_survive_archiving(self):
        before = stage_progress(
            self.participation
        )[Stage.PREPARATION]

        self.assertEqual(before["total"], 2)
        self.assertEqual(before["confirmed"], 1)
        self.assertEqual(before["percent"], 50)

        self.move_to_stay_and_assign_task()

        after = stage_progress(
            self.participation
        )[Stage.PREPARATION]

        self.assertEqual(after, before)

        confirmed = PersonalTask.objects.get(
            pk=self.old_tasks[0].pk
        )
        self.assertEqual(
            confirmed.status,
            TaskStatus.CONFIRMED,
        )
        self.assertEqual(
            confirmed.reviewed_by_id,
            self.curator.pk,
        )

    def test_curator_cannot_review_stay_task(self):
        task = self.move_to_stay_and_assign_task()
        task = submit_task(self.student, task)

        with self.assertRaises(PermissionDenied_):
            review_task(
                self.curator,
                task,
                approve=True,
            )

        task.refresh_from_db()
        self.assertEqual(
            task.status,
            TaskStatus.AWAITING_CONFIRMATION,
        )
        self.assertIsNone(task.reviewed_by_id)

        reviewed = review_task(
            self.buddy,
            task,
            approve=True,
        )
        self.assertEqual(
            reviewed.status,
            TaskStatus.CONFIRMED,
        )
        self.assertEqual(
            reviewed.reviewed_by_id,
            self.buddy.pk,
        )