from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from django.db import close_old_connections, connection
from django.test import TransactionTestCase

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
    review_task,
    stage_progress,
    submit_task,
)


class IndependentD07Tests(TransactionTestCase):
    def setUp(self):
        # Проверяем переходы задач, не вызывая внешний планировщик.
        reminder_patch = patch(
            "exchange.services.recalculate_reminders"
        )
        reminder_patch.start()
        self.addCleanup(reminder_patch.stop)

        self.curator = self.user("curator", User.Role.CURATOR)
        self.student = self.user("student", User.Role.STUDENT)
        self.buddy = self.user("buddy", User.Role.BUDDY)
        self.other_buddy = self.user("other-buddy", User.Role.BUDDY)

        first = University.objects.create(name="D07 From")
        second = University.objects.create(name="D07 To")
        route = ExchangeRoute.objects.create(
            name="D07 Route",
            from_university=first,
            to_university=second,
        )
        self.participation = ExchangeParticipation.objects.create(
            student=self.student,
            curator=self.curator,
            route=route,
        )
        self.task = self.make_task(1)

    def user(self, label, role):
        return User.objects.create_user(
            email=f"d07-{label}@example.invalid",
            password=None,
            full_name="D07 Synthetic User",
            role=role,
            is_approved=True,
            email_verified=True,
        )

    def make_task(self, order, stage=Stage.PREPARATION):
        item = ChecklistItem.objects.create(
            route=self.participation.route,
            title=f"D07 {order}",
            stage=stage,
            display_order=order,
        )
        return PersonalTask.objects.create(
            participation=self.participation,
            item=item,
            assigned_by=self.curator,
        )

    def test_four_statuses_and_resubmission_clear_old_decision(self):
        self.assertEqual(self.task.status, TaskStatus.PENDING)

        task = submit_task(
            self.student, self.task, "First submission"
        )
        self.assertEqual(
            task.status, TaskStatus.AWAITING_CONFIRMATION
        )

        task = review_task(
            self.curator, task, False, "Please revise"
        )
        self.assertEqual(task.status, TaskStatus.NEEDS_REVISION)
        self.assertEqual(task.reviewed_by_id, self.curator.pk)
        self.assertIsNotNone(task.reviewed_at)

        task = submit_task(
            self.student, task, "Revised submission"
        )
        self.assertEqual(
            task.status, TaskStatus.AWAITING_CONFIRMATION
        )
        self.assertIsNone(task.reviewed_by_id)
        self.assertIsNone(task.reviewed_at)
        self.assertEqual(task.review_comment, "")

        task = review_task(self.curator, task, True)
        self.assertEqual(task.status, TaskStatus.CONFIRMED)
        self.assertEqual(task.reviewed_by_id, self.curator.pk)
        self.assertIsNotNone(task.reviewed_at)

        with self.assertRaises(ValueError):
            submit_task(self.student, task)

    def test_two_of_five_is_forty_percent(self):
        tasks = [self.task] + [
            self.make_task(i) for i in range(2, 6)
        ]
        for task in tasks[:2]:
            submitted = submit_task(self.student, task)
            review_task(self.curator, submitted, True)

        row = stage_progress(
            self.participation
        )[Stage.PREPARATION]

        self.assertEqual(row["total"], 5)
        self.assertEqual(row["confirmed"], 2)
        self.assertEqual(row["percent"], 40)

    def test_other_student_cannot_submit(self):
        stranger = self.user("stranger", User.Role.STUDENT)

        with self.assertRaises(PermissionDenied_):
            submit_task(stranger, self.task)

        self.task.refresh_from_db()
        self.assertEqual(self.task.status, TaskStatus.PENDING)

    def test_stay_review_author_is_current_buddy(self):
        self.participation.current_stage = Stage.STAY
        self.participation.save(update_fields=["current_stage"])

        BuddyAssignment.objects.create(
            participation=self.participation,
            buddy=self.buddy,
            assigned_by=self.curator,
        )
        task = submit_task(
            self.student, self.make_task(1, Stage.STAY)
        )

        for unauthorized in (self.curator, self.other_buddy):
            with self.assertRaises(PermissionDenied_):
                review_task(unauthorized, task, True)

        reviewed = review_task(self.buddy, task, True)
        self.assertEqual(
            reviewed.reviewed_by_id, self.buddy.pk
        )

    def test_competing_decisions_only_one_is_saved(self):
        self.assertEqual(
            connection.vendor,
            "postgresql",
            "This concurrency check requires PostgreSQL",
        )
        submit_task(self.student, self.task)
        barrier = Barrier(2)

        def worker(approve):
            close_old_connections()
            try:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SET statement_timeout = '10s'"
                    )
                    cursor.execute("SET lock_timeout = '5s'")

                actor = User.objects.get(pk=self.curator.pk)
                task = PersonalTask.objects.get(pk=self.task.pk)

                # Оба запроса начинают с одной версии задачи.
                barrier.wait(timeout=10)

                try:
                    review_task(
                        actor, task, approve,
                        "Concurrent decision",
                    )
                    return "saved", approve

                except ValueError as exc:
                    if str(exc) != "Задача не ожидает проверки":
                        raise
                    return "rejected", approve
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(worker, True)
            second = pool.submit(worker, False)
            results = [
                first.result(timeout=30),
                second.result(timeout=30),
            ]

        self.assertCountEqual(
            [state for state, _ in results],
            ["saved", "rejected"],
        )
        winner = next(
            approve
            for state, approve in results
            if state == "saved"
        )

        self.task.refresh_from_db()
        expected = (
            TaskStatus.CONFIRMED
            if winner
            else TaskStatus.NEEDS_REVISION
        )
        self.assertEqual(self.task.status, expected)
        self.assertEqual(
            self.task.reviewed_by_id, self.curator.pk
        )
        self.assertIsNotNone(self.task.reviewed_at)