from django.db import IntegrityError
from django.test import TestCase

from accounts.models import StudentProfile, User
from .models import (BuddyAssignment, ExchangeParticipation, ExchangeRoute,
                     Stage, University)
from .services import assign_buddy


def user(email, role, approved=True, full_name="Тестовый Пользователь"):
    return User.objects.create_user(
        email=email, password="Passw0rd!", role=role, is_approved=approved,
        full_name=full_name, notifications_enabled=True)


class ConstraintTests(TestCase):

    def setUp(self):
        self.u1 = University.objects.create(name="Вуз А")
        self.u2 = University.objects.create(name="Вуз Б")
        self.route = ExchangeRoute.objects.create(
            name="А—Б", from_university=self.u1, to_university=self.u2)
        self.curator = user("c@ex.com", User.Role.CURATOR)
        self.student = user("s@ex.com", User.Role.STUDENT)

    def test_route_universities_must_differ(self):
        with self.assertRaises(IntegrityError):
            ExchangeRoute.objects.create(
                name="А—А", from_university=self.u1, to_university=self.u1)

    def test_one_active_participation_per_student(self):
        ExchangeParticipation.objects.create(
            student=self.student, curator=self.curator, route=self.route)
        with self.assertRaises(IntegrityError):
            ExchangeParticipation.objects.create(
                student=self.student, curator=self.curator, route=self.route)

    def test_one_active_buddy_assignment(self):
        p = ExchangeParticipation.objects.create(
            student=self.student, curator=self.curator, route=self.route)
        b1 = user("b1@ex.com", User.Role.BUDDY)
        b2 = user("b2@ex.com", User.Role.BUDDY)
        assign_buddy(self.curator, p, b1)
        assign_buddy(self.curator, p, b2)  # замена: старое закрыто, новое активно
        self.assertEqual(
            BuddyAssignment.objects.filter(participation=p, ended_at__isnull=True).count(), 1)
        self.assertEqual(
            p.buddy_assignments.get(ended_at__isnull=True).buddy, b2)


class AccessTests(TestCase):

    def setUp(self):
        self.u1 = University.objects.create(name="Вуз А")
        self.u2 = University.objects.create(name="Вуз Б")
        self.route = ExchangeRoute.objects.create(
            name="А—Б", from_university=self.u1, to_university=self.u2)
        self.curator = user("c@ex.com", User.Role.CURATOR)
        self.other_curator = user("c2@ex.com", User.Role.CURATOR)
        self.student = user("s@ex.com", User.Role.STUDENT)

    def test_student_cannot_create_university(self):
        self.client.force_login(self.student)
        response = self.client.post("/exchange/universities/create/", {"name": "Хак"})
        self.assertEqual(response.status_code, 302)  # curator_required переводит на home
        self.assertFalse(University.objects.filter(name="Хак").exists())

    def test_curator_cannot_edit_foreign_participation(self):
        p = ExchangeParticipation.objects.create(
            student=self.student, curator=self.curator, route=self.route)
        self.client.force_login(self.other_curator)
        response = self.client.post(f"/exchange/participations/{p.id}/edit/",
                                    {"route": self.route.id, "current_stage": 2})
        self.assertEqual(response.status_code, 403)
        p.refresh_from_db()
        self.assertEqual(p.current_stage, Stage.PREPARATION)

    def test_buddy_field_injection_ignored(self):
        """Подмена закрытого поля: POST с buddy не создаёт назначение."""
        buddy = user("b@ex.com", User.Role.BUDDY)
        self.client.force_login(self.curator)

        self.student.email_verified = True  # почта подтверждена - иначе участие запрещено
        self.student.save(update_fields=["email_verified"])
        StudentProfile.objects.create(user=self.student, curator=self.curator)
        self.client.post(
            f"/exchange/students/{self.student.id}/participation/create/",
            {"route": self.route.id, "current_stage": 1, "buddy": buddy.id})
        p = ExchangeParticipation.objects.get(student=self.student)
        self.assertEqual(p.buddy_assignments.count(), 0)


# Персональные задачи  

from datetime import timedelta
from unittest.mock import patch

from django.core import mail
from django.utils import timezone

from accounts.models import AuditEvent, BuddyProfile
from .models import ChecklistItem, PersonalTask, TaskStatus
from .permissions import (can_create_shared_item, can_edit_shared_item,
                          can_view_task)
from .services import (PermissionDenied_, advance_stage, assign_task,
                       end_assignment, review_task, set_task_deadline,
                       stage_progress, submit_task, tasks_for_participation)


class PersonalTaskTests(TestCase):

    def setUp(self):
        self.u1 = University.objects.create(name="Вуз А")
        self.u2 = University.objects.create(name="Вуз Б")
        self.route = ExchangeRoute.objects.create(
            name="А—Б", from_university=self.u1, to_university=self.u2)
        self.other_route = ExchangeRoute.objects.create(
            name="Б—А", from_university=self.u2, to_university=self.u1)
        self.item1 = ChecklistItem.objects.create(
            route=self.route, stage=Stage.PREPARATION, title="Паспорт", display_order=1)
        self.item2 = ChecklistItem.objects.create(
            route=self.route, stage=Stage.PREPARATION, title="Виза", display_order=2)
        self.item_stage2 = ChecklistItem.objects.create(
            route=self.route, stage=Stage.STAY, title="Регистрация", display_order=1)
        self.foreign_item = ChecklistItem.objects.create(
            route=self.other_route, stage=Stage.PREPARATION, title="Чужой пункт")
        self.curator = user("c@ex.com", User.Role.CURATOR)
        self.other_curator = user("c2@ex.com", User.Role.CURATOR)
        self.student = user("s@ex.com", User.Role.STUDENT)
        self.other_student = user("s2@ex.com", User.Role.STUDENT)
        self.buddy = user("b@ex.com", User.Role.BUDDY)
        self.p = ExchangeParticipation.objects.create(
            student=self.student, curator=self.curator, route=self.route)
        self.future = timezone.now() + timedelta(days=7)

    def _move_to_stay(self):
        """Переводим участие на этап stay и назначаем buddy."""
        advance_stage(self.curator, self.p)
        self.p.refresh_from_db()
        assign_buddy(self.curator, self.p, self.buddy)
    
    def test_submit_emails_curator_in_russian_on_preparation(self):
        """Письмо о задаче на проверке куратору — на русском."""
        self.curator.email_verified = True
        self.curator.save(update_fields=["email_verified"])
        task, _ = assign_task(self.curator, self.p, self.item1)
        with self.captureOnCommitCallbacks(execute=True):
            submit_task(self.student, task)
        self.assertEqual(len(mail.outbox), 1)
        letter = mail.outbox[0]
        self.assertEqual(letter.to, [self.curator.email])
        self.assertIn("ожидает вашей проверки", letter.subject)

    def test_submit_emails_buddy_in_english_on_stay(self):
        """Buddy — письмо только на английском."""
        self.buddy.email_verified = True
        self.buddy.save(update_fields=["email_verified"])
        self._move_to_stay()
        task, _ = assign_task(self.buddy, self.p, self.item_stage2)
        with self.captureOnCommitCallbacks(execute=True):
            submit_task(self.student, task)
        self.assertEqual(len(mail.outbox), 1)
        letter = mail.outbox[0]
        self.assertEqual(letter.to, [self.buddy.email])
        self.assertIn("waiting for your review", letter.subject)
        self.assertIn("submitted the task", letter.body)

    # ограничения и назначение 

    def test_unique_task_per_item(self):
        PersonalTask.objects.create(
            participation=self.p, item=self.item1, assigned_by=self.curator)
        with self.assertRaises(IntegrityError):
            PersonalTask.objects.create(
                participation=self.p, item=self.item1, assigned_by=self.curator)

    def test_assign_task_writes_audit_event(self):
        task, created = assign_task(self.curator, self.p, self.item1, self.future)
        self.assertTrue(created)
        self.assertEqual(task.status, TaskStatus.PENDING)
        self.assertEqual(task.due_at, self.future)
        event = AuditEvent.objects.get(operation="task.assign")
        self.assertEqual(event.object_id, str(task.pk))
        self.assertEqual(event.actor, self.curator)
        self.assertEqual(event.result, "success")

    def test_assign_task_is_idempotent(self):
        task1, _ = assign_task(self.curator, self.p, self.item1, self.future)
        task2, created = assign_task(self.curator, self.p, self.item1, None)
        self.assertFalse(created)
        self.assertEqual(task1.pk, task2.pk)
        task2.refresh_from_db()
        self.assertEqual(task2.due_at, self.future)  # повтор не затирает данные
        self.assertEqual(PersonalTask.objects.count(), 1)
        self.assertEqual(
            AuditEvent.objects.filter(operation="task.assign").count(), 1)
    def test_assign_rejects_stale_participation_after_completion(self):
        stale_participation = ExchangeParticipation.objects.get(pk=self.p.pk)
        complete_exchange(self.curator, self.p)

        with self.assertRaises(PermissionDenied_):
            assign_task(self.curator, stale_participation, self.item1)

        self.assertFalse(PersonalTask.objects.filter(
            participation_id=self.p.pk,
        ).exists())

    def test_assign_rejects_foreign_item(self):
        with self.assertRaises(ValueError):
            assign_task(self.curator, self.p, self.foreign_item)
        self.assertEqual(PersonalTask.objects.count(), 0)

    def test_assign_rejects_archived_item(self):
        self.item1.is_archived = True
        self.item1.save()
        with self.assertRaises(PermissionDenied_):
            assign_task(self.curator, self.p, self.item1)

    def test_assign_rejects_past_deadline(self):
        with self.assertRaises(ValueError):
            assign_task(self.curator, self.p, self.item1,
                        timezone.now() - timedelta(days=1))

    def test_assign_rejects_foreign_curator(self):
        with self.assertRaises(PermissionDenied_):
            assign_task(self.other_curator, self.p, self.item1)

    # разделение ответственности по этапам

    def test_curator_cannot_assign_stay_item(self):
        """Задачи stay назначает только buddy, даже на этапе stay."""
        self._move_to_stay()
        with self.assertRaises(PermissionDenied_):
            assign_task(self.curator, self.p, self.item_stage2)

    def test_curator_cannot_assign_future_stage_item(self):
        """Назначаются только пункты текущего этапа."""
        with self.assertRaises(PermissionDenied_):
            assign_task(self.curator, self.p, self.item_stage2)

    def test_buddy_assigns_stay_item_on_stay(self):
        self._move_to_stay()
        task, created = assign_task(self.buddy, self.p, self.item_stage2, self.future)
        self.assertTrue(created)
        self.assertEqual(task.assigned_by, self.buddy)

    def test_buddy_cannot_assign_before_stay(self):
        assign_buddy(self.curator, self.p, self.buddy)  # этап ещё preparation
        with self.assertRaises(PermissionDenied_):
            assign_task(self.buddy, self.p, self.item_stage2)

    def test_buddy_cannot_assign_preparation_item(self):
        self._move_to_stay()
        with self.assertRaises(PermissionDenied_):
            assign_task(self.buddy, self.p, self.item1)

    # срок задачи

    def test_deadline_change_writes_audit_event(self):
        task, _ = assign_task(self.curator, self.p, self.item1, self.future)
        new_due = self.future + timedelta(days=3)
        set_task_deadline(self.curator, task, new_due)
        task.refresh_from_db()
        self.assertEqual(task.due_at, new_due)
        event = AuditEvent.objects.get(operation="deadline.change", result="success")
        self.assertEqual(event.object_id, str(task.pk))

    def test_deadline_change_sends_email_with_new_date(self):
        self.student.email_verified = True
        self.student.save(update_fields=["email_verified"])
        task, _ = assign_task(self.curator, self.p, self.item1, self.future)
        new_due = self.future + timedelta(days=3)
        set_task_deadline(self.curator, task, new_due)
        self.assertEqual(len(mail.outbox), 1)
        letter = mail.outbox[0]
        self.assertEqual(letter.to, [self.student.email])
        self.assertIn("Паспорт", letter.subject)
        # в письме уже новый срок в поясе вуза этапа и защищённая ссылка
        task_tz = task_zoneinfo(task)
        expected = (timezone.localtime(new_due, task_tz).strftime("%d.%m.%Y %H:%M")
                    + f" ({task_tz.key})")
        self.assertIn(expected, letter.body)
        self.assertIn(f"/exchange/tasks/{task.pk}/", letter.body)

    def test_deadline_change_skips_email_after_consent_revocation(self):
        task, _ = assign_task(self.curator, self.p, self.item1, self.future)
        User.objects.filter(pk=self.student.pk).update(
            consent_revoked_at=timezone.now(),
        )
        new_due = self.future + timedelta(days=3)

        with patch("exchange.services.send_deadline_changed") as send:
            set_task_deadline(self.curator, task, new_due)

        send.assert_not_called()
        task.refresh_from_db()
        self.assertEqual(task.due_at, new_due)

    def test_deadline_email_failure_keeps_saved_deadline(self):
        """Ошибка отправки не откатывает срок и отражается в аудите."""
        task, _ = assign_task(self.curator, self.p, self.item1, self.future)
        new_due = self.future + timedelta(days=3)
        with patch("exchange.services.send_deadline_changed", side_effect=RuntimeError):
            set_task_deadline(self.curator, task, new_due)
        task.refresh_from_db()
        self.assertEqual(task.due_at, new_due)  # срок сохранён
        event = AuditEvent.objects.get(operation="deadline.change", result="error")
        self.assertEqual(event.reason_code, "mail_unknown")

    def test_deadline_change_rejects_stale_task_after_completion(self):
        task, _ = assign_task(self.curator, self.p, self.item1, self.future)
        stale_task = PersonalTask.objects.select_related(
            "participation", "item",
        ).get(pk=task.pk)
        complete_exchange(self.curator, self.p)

        with self.assertRaises(PermissionDenied_):
            set_task_deadline(
                self.curator, stale_task, self.future + timedelta(days=3),
            )

        task.refresh_from_db()
        self.assertEqual(task.due_at, self.future)

    def test_deadline_change_denied_for_student(self):
        task, _ = assign_task(self.curator, self.p, self.item1)
        with self.assertRaises(PermissionDenied_):
            set_task_deadline(self.student, task, self.future)

    def test_buddy_changes_stay_task_deadline(self):
        self._move_to_stay()
        task, _ = assign_task(self.buddy, self.p, self.item_stage2, self.future)
        new_due = self.future + timedelta(days=5)
        set_task_deadline(self.buddy, task, new_due)
        task.refresh_from_db()
        self.assertEqual(task.due_at, new_due)

    def test_buddy_cannot_change_preparation_task_deadline(self):
        assign_buddy(self.curator, self.p, self.buddy)
        task, _ = assign_task(self.curator, self.p, self.item1, self.future)
        with self.assertRaises(PermissionDenied_):
            set_task_deadline(self.buddy, task, self.future + timedelta(days=1))

    # просрочка

    def test_is_overdue_rules(self):
        past = timezone.now() - timedelta(days=1)
        task = PersonalTask.objects.create(
            participation=self.p, item=self.item1, assigned_by=self.curator,
            status=TaskStatus.PENDING, due_at=past)
        self.assertTrue(task.is_overdue())
        for status, expected in [
                (TaskStatus.NEEDS_REVISION, True),
                (TaskStatus.AWAITING_CONFIRMATION, False),
                (TaskStatus.CONFIRMED, False)]:
            task.status = status
            self.assertEqual(task.is_overdue(), expected, status)
        task.status = TaskStatus.PENDING
        task.due_at = None
        self.assertFalse(task.is_overdue())          # без срока — не просрочена
        task.due_at = past
        task.is_archived = True
        self.assertFalse(task.is_overdue())          # архив — не просрочена
        task.is_archived = False
        task.due_at = self.future
        self.assertFalse(task.is_overdue())          # срок в будущем

    # чтение: своё, текущий этап, без архива

    def test_student_sees_only_current_stage_tasks(self):
        t1, _ = assign_task(self.curator, self.p, self.item1)
        t2 = PersonalTask.objects.create(
            participation=self.p, item=self.item_stage2, assigned_by=self.curator)
        self.assertTrue(can_view_task(self.student, t1))
        self.assertFalse(can_view_task(self.student, t2))  # этап ещё не наступил

    def test_curator_sees_all_stages(self):
        t2 = PersonalTask.objects.create(
            participation=self.p, item=self.item_stage2, assigned_by=self.curator)
        self.assertTrue(can_view_task(self.curator, t2))

    def test_buddy_sees_only_current_stage(self):
        t1, _ = assign_task(self.curator, self.p, self.item1)
        assign_buddy(self.curator, self.p, self.buddy)
        self.assertTrue(can_view_task(self.buddy, t1))
        advance_stage(self.curator, self.p)
        t1 = PersonalTask.objects.get(pk=t1.pk)  # участие обновилось
        self.assertFalse(can_view_task(self.buddy, t1))  # этап ушёл вперёд

    def test_foreign_student_cannot_view_task(self):
        t1, _ = assign_task(self.curator, self.p, self.item1)
        self.assertFalse(can_view_task(self.other_student, t1))

    # представления

    def test_my_tasks_page_lists_current_stage_only(self):
        assign_task(self.curator, self.p, self.item1)
        PersonalTask.objects.create(
            participation=self.p, item=self.item_stage2, assigned_by=self.curator)
        PersonalTask.objects.create(
            participation=self.p, item=self.item2, assigned_by=self.curator,
            is_archived=True)
        self.client.force_login(self.student)
        response = self.client.get("/exchange/tasks/")
        self.assertEqual(response.status_code, 200)
        titles = [t.item.title for t in response.context["tasks"]]
        self.assertEqual(titles, ["Паспорт"])  # будущий этап и архив скрыты

    def test_task_detail_forbidden_for_foreign_student(self):
        task, _ = assign_task(self.curator, self.p, self.item1)
        self.client.force_login(self.other_student)
        response = self.client.get(f"/exchange/tasks/{task.pk}/")
        self.assertEqual(response.status_code, 403)

    def test_assign_view_post_creates_tasks_once(self):
        self.client.force_login(self.curator)
        url = f"/exchange/participations/{self.p.pk}/tasks/assign/"
        data = {"items": [self.item1.pk, self.item2.pk], "due_at": ""}
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(PersonalTask.objects.count(), 2)
        response = self.client.post(url, data)  # повтор безопасен
        self.assertEqual(response.status_code, 302)
        self.assertEqual(PersonalTask.objects.count(), 2)

    def test_assign_view_denied_for_foreign_curator(self):
        self.client.force_login(self.other_curator)
        response = self.client.post(
            f"/exchange/participations/{self.p.pk}/tasks/assign/",
            {"items": [self.item1.pk], "due_at": ""})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(PersonalTask.objects.count(), 0)

    def test_assign_view_allows_buddy_on_stay(self):
        self._move_to_stay()
        self.client.force_login(self.buddy)
        response = self.client.post(
            f"/exchange/participations/{self.p.pk}/tasks/assign/",
            {"items": [self.item_stage2.pk], "due_at": ""})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            PersonalTask.objects.get(item=self.item_stage2).assigned_by, self.buddy)
        

# Смена маршрута участия

from .services import change_route


class RouteChangeTests(TestCase):

    def setUp(self):
        self.u1 = University.objects.create(name="Вуз А")
        self.u2 = University.objects.create(name="Вуз Б")
        self.u3 = University.objects.create(name="Вуз В")
        self.route_a = ExchangeRoute.objects.create(
            name="А—Б", from_university=self.u1, to_university=self.u2)
        self.route_b = ExchangeRoute.objects.create(
            name="А—В", from_university=self.u1, to_university=self.u3)
        self.item_a1 = ChecklistItem.objects.create(
            route=self.route_a, stage=Stage.PREPARATION, title="Паспорт", display_order=1)
        self.item_a2 = ChecklistItem.objects.create(
            route=self.route_a, stage=Stage.PREPARATION, title="Виза", display_order=2)
        self.item_b1 = ChecklistItem.objects.create(
            route=self.route_b, stage=Stage.PREPARATION, title="Страховка", display_order=1)
        self.curator = user("c@ex.com", User.Role.CURATOR)
        self.other_curator = user("c2@ex.com", User.Role.CURATOR)
        self.student = user("s@ex.com", User.Role.STUDENT)
        self.p = ExchangeParticipation.objects.create(
            student=self.student, curator=self.curator, route=self.route_a)

    def test_route_change_archives_old_route_tasks(self):
        t1, _ = assign_task(self.curator, self.p, self.item_a1)
        t2, _ = assign_task(self.curator, self.p, self.item_a2)
        change_route(self.curator, self.p, self.route_b)
        self.p.refresh_from_db()
        self.assertEqual(self.p.route, self.route_b)
        for t in (t1, t2):
            t.refresh_from_db()
            self.assertTrue(t.is_archived)  # история сохранена, не удалена
        self.assertEqual(PersonalTask.objects.count(), 2)

    def test_route_change_allows_assigning_new_route_items(self):
        assign_task(self.curator, self.p, self.item_a1)
        change_route(self.curator, self.p, self.route_b)
        self.p.refresh_from_db()  # сервис сохранил новый маршрут в БД
        task, created = assign_task(self.curator, self.p, self.item_b1)
        self.assertTrue(created)  # уникальность не мешает

    def test_same_route_keeps_tasks_active(self):
        t1, _ = assign_task(self.curator, self.p, self.item_a1)
        change_route(self.curator, self.p, self.route_a)  # маршрут не менялся
        t1.refresh_from_db()
        self.assertFalse(t1.is_archived)

    def test_route_change_denied_for_foreign_curator(self):
        with self.assertRaises(PermissionDenied_):
            change_route(self.other_curator, self.p, self.route_b)
        self.p.refresh_from_db()
        self.assertEqual(self.p.route, self.route_a)

    def test_route_change_to_archived_route_rejected(self):
        self.route_b.is_archived = True
        self.route_b.save()
        with self.assertRaises(ValueError):
            change_route(self.curator, self.p, self.route_b)

    def test_student_list_shows_nothing_after_route_change(self):
        assign_task(self.curator, self.p, self.item_a1)
        self.client.force_login(self.curator)
        response = self.client.post(
            f"/exchange/participations/{self.p.pk}/edit/",
            {"route": self.route_b.pk, "current_stage": Stage.PREPARATION})
        self.assertEqual(response.status_code, 302)
        self.client.force_login(self.student)
        response = self.client.get("/exchange/tasks/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["tasks"]), [])
        # задача старого маршрута не удалена, а заархивирована
        task = PersonalTask.objects.get()
        self.assertTrue(task.is_archived)

    def test_progress_ignores_previous_route_tasks(self):
        # сценарий бага: задачи старого маршрута невидимы, но считаются
        t1, _ = assign_task(self.curator, self.p, self.item_a1)
        t2, _ = assign_task(self.curator, self.p, self.item_a2)
        submit_task(self.student, t1)
        review_task(self.curator, PersonalTask.objects.get(pk=t1.pk), approve=True)
        submit_task(self.student, t2)
        review_task(self.curator, PersonalTask.objects.get(pk=t2.pk), approve=True)
        change_route(self.curator, self.p, self.route_b)
        self.p.refresh_from_db()
        t3, _ = assign_task(self.curator, self.p, self.item_b1)
        submit_task(self.student, t3)
        review_task(self.curator, PersonalTask.objects.get(pk=t3.pk), approve=True)
        row = stage_progress(self.p)[Stage.PREPARATION]
        # видна и должна считаться только задача нового маршрута: 1 из 1
        self.assertEqual(row["total"], 1)
        self.assertEqual(row["confirmed"], 1)
        self.assertEqual(row["percent"], 100)


class TaskReactivationTests(TestCase):
    """Возврат студента на прежний маршрут: задачи назначаются заново."""

    def setUp(self):
        self.u1 = University.objects.create(name="Вуз А")
        self.u2 = University.objects.create(name="Вуз Б")
        self.u3 = University.objects.create(name="Вуз В")
        self.route_a = ExchangeRoute.objects.create(
            name="А—Б", from_university=self.u1, to_university=self.u2)
        self.route_b = ExchangeRoute.objects.create(
            name="А—В", from_university=self.u1, to_university=self.u3)
        self.item_a = ChecklistItem.objects.create(
            route=self.route_a, stage=Stage.PREPARATION, title="Паспорт", display_order=1)
        self.item_b = ChecklistItem.objects.create(
            route=self.route_b, stage=Stage.PREPARATION, title="Страховка", display_order=1)
        self.curator = user("c@ex.com", User.Role.CURATOR)
        self.student = user("s@ex.com", User.Role.STUDENT)
        self.p = ExchangeParticipation.objects.create(
            student=self.student, curator=self.curator, route=self.route_a)
        self.future = timezone.now() + timedelta(days=7)

    def _roundtrip(self):
        """A -> B -> A: задача маршрута A оказывается в архиве."""
        assign_task(self.curator, self.p, self.item_a, self.future)
        change_route(self.curator, self.p, self.route_b)
        self.p.refresh_from_db()
        change_route(self.curator, self.p, self.route_a)
        self.p.refresh_from_db()

    def test_reassign_after_roundtrip_revives_archived_task(self):
        self._roundtrip()
        new_due = self.future + timedelta(days=10)
        task, created = assign_task(self.curator, self.p, self.item_a, new_due)
        self.assertTrue(created)              # это новое назначение, а не повтор
        self.assertFalse(task.is_archived)
        self.assertEqual(task.status, TaskStatus.PENDING)
        self.assertEqual(task.due_at, new_due)  # срок из нового назначения
        self.assertEqual(PersonalTask.objects.count(), 1)  # строка одна

    def test_reactivation_clears_submission_and_review(self):
        self._roundtrip()
        task = PersonalTask.objects.get()
        task.status = TaskStatus.NEEDS_REVISION
        task.submission_comment = "старое решение"
        task.submitted_at = timezone.now()
        task.reviewed_by = self.curator
        task.reviewed_at = timezone.now()
        task.review_comment = "старая причина"
        task.save()
        task, _ = assign_task(self.curator, self.p, self.item_a)
        self.assertEqual(task.status, TaskStatus.PENDING)
        self.assertEqual(task.submission_comment, "")
        self.assertIsNone(task.submitted_at)
        self.assertIsNone(task.reviewed_by)
        self.assertIsNone(task.reviewed_at)
        self.assertEqual(task.review_comment, "")

    def test_reactivation_writes_new_audit_event(self):
        self._roundtrip()
        assign_task(self.curator, self.p, self.item_a)
        self.assertEqual(
            AuditEvent.objects.filter(operation="task.assign").count(), 2)

    def test_student_sees_revived_task(self):
        self._roundtrip()
        self.client.force_login(self.curator)
        response = self.client.post(
            f"/exchange/participations/{self.p.pk}/tasks/assign/",
            {"items": [self.item_a.pk], "due_at": ""})
        self.assertEqual(response.status_code, 302)
        self.client.force_login(self.student)
        response = self.client.get("/exchange/tasks/")
        titles = [t.item.title for t in response.context["tasks"]]
        self.assertEqual(titles, ["Паспорт"])


class UnconfirmedStudentVisibilityTests(TestCase):
    """Студенты без подтверждённой почты не показываются куратору."""

    def setUp(self):
        self.curator = user("curator@ex.com", User.Role.CURATOR)
        self.confirmed = user("confirmed@ex.com", User.Role.STUDENT)
        self.confirmed.email_verified = True
        self.confirmed.save(update_fields=["email_verified"])
        self.unconfirmed = user("unconfirmed@ex.com", User.Role.STUDENT)
        StudentProfile.objects.create(user=self.confirmed, curator=self.curator)
        StudentProfile.objects.create(user=self.unconfirmed, curator=self.curator)

    def test_list_shows_only_confirmed_students(self):
        self.client.force_login(self.curator)
        response = self.client.get("/exchange/students/")
        emails = [p.user.email for p in response.context["profiles"]]
        self.assertEqual(emails, ["confirmed@ex.com"])

    def test_participation_create_forbidden_for_unconfirmed(self):
        self.client.force_login(self.curator)
        response = self.client.get(
            f"/exchange/students/{self.unconfirmed.pk}/participation/create/")
        self.assertEqual(response.status_code, 403)


class TaskTransitionTests(TestCase):
    """подача, подтверждение, возврат на доработку."""

    def setUp(self):
        self.u1 = University.objects.create(name="Вуз А")
        self.u2 = University.objects.create(name="Вуз Б")
        self.route = ExchangeRoute.objects.create(
            name="А—Б", from_university=self.u1, to_university=self.u2)
        self.item1 = ChecklistItem.objects.create(
            route=self.route, stage=Stage.PREPARATION, title="Паспорт", display_order=1)
        self.item_stage2 = ChecklistItem.objects.create(
            route=self.route, stage=Stage.STAY, title="Регистрация", display_order=1)
        self.curator = user("c@ex.com", User.Role.CURATOR)
        self.student = user("s@ex.com", User.Role.STUDENT)
        self.other_student = user("s2@ex.com", User.Role.STUDENT)
        self.buddy = user("b@ex.com", User.Role.BUDDY)
        self.p = ExchangeParticipation.objects.create(
            student=self.student, curator=self.curator, route=self.route)
        self.future = timezone.now() + timedelta(days=7)

    def _move_to_stay(self):
        advance_stage(self.curator, self.p)
        self.p.refresh_from_db()
        assign_buddy(self.curator, self.p, self.buddy)

    # подача 

    def test_submit_pending_marks_awaiting_confirmation(self):
        task, _ = assign_task(self.curator, self.p, self.item1)
        submit_task(self.student, task, "готово")
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.AWAITING_CONFIRMATION)
        self.assertIsNotNone(task.submitted_at)
        self.assertEqual(task.submission_comment, "готово")
        self.assertIsNone(task.reviewed_by)

    def test_resubmit_clears_previous_review(self):
        task, _ = assign_task(self.curator, self.p, self.item1)
        task.status = TaskStatus.NEEDS_REVISION
        task.reviewed_by = self.curator
        task.reviewed_at = timezone.now()
        task.review_comment = "исправить дату"
        task.save()
        submit_task(self.student, task)
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.AWAITING_CONFIRMATION)
        self.assertIsNone(task.reviewed_by)
        self.assertIsNone(task.reviewed_at)
        self.assertEqual(task.review_comment, "")

    def test_submit_rejects_awaiting_or_confirmed(self):
        task, _ = assign_task(self.curator, self.p, self.item1)
        submit_task(self.student, task)
        with self.assertRaises(ValueError):
            submit_task(self.student, task)  # повтор из awaiting
        task.refresh_from_db()
        task.status = TaskStatus.CONFIRMED
        task.save()
        with self.assertRaises(ValueError):
            submit_task(self.student, task)  # из confirmed
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.CONFIRMED)

    def test_submit_rejects_foreign_student(self):
        task, _ = assign_task(self.curator, self.p, self.item1)
        with self.assertRaises(PermissionDenied_):
            submit_task(self.other_student, task)
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.PENDING)

    def test_submit_allows_overdue_pending(self):
        past = timezone.now() - timedelta(days=1)
        task, _ = assign_task(self.curator, self.p, self.item1, self.future)
        PersonalTask.objects.filter(pk=task.pk).update(due_at=past)
        task.refresh_from_db()
        self.assertTrue(task.is_overdue())
        submit_task(self.student, task)
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.AWAITING_CONFIRMATION)

    def test_submit_rejects_archived_or_wrong_stage(self):
        task, _ = assign_task(self.curator, self.p, self.item1)
        PersonalTask.objects.filter(pk=task.pk).update(is_archived=True)
        task.refresh_from_db()
        with self.assertRaises(ValueError):
            submit_task(self.student, task)

    # проверка

    def _stay_task_on_review(self):
        """Задача этапа stay в awaiting_confirmation, buddy назначен."""
        self._move_to_stay()
        task, _ = assign_task(self.buddy, self.p, self.item_stage2)
        submit_task(self.student, task)
        return PersonalTask.objects.get(pk=task.pk)

    def test_buddy_confirms_stay_task(self):
        task = self._stay_task_on_review()
        review_task(self.buddy, task, approve=True)
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.CONFIRMED)
        self.assertEqual(task.reviewed_by, self.buddy)
        self.assertIsNotNone(task.reviewed_at)

    def test_repeat_review_does_not_overwrite(self):
        task = self._stay_task_on_review()
        review_task(self.buddy, task, approve=True)
        first_at = PersonalTask.objects.get(pk=task.pk).reviewed_at
        with self.assertRaises(ValueError):
            review_task(self.buddy, task, approve=False, comment="ещё раз")
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.CONFIRMED)
        self.assertEqual(task.reviewed_at, first_at)
        self.assertEqual(task.review_comment, "")

    def test_curator_cannot_review_stay_task(self):
        task = self._stay_task_on_review()
        with self.assertRaises(PermissionDenied_):
            review_task(self.curator, task, approve=True)
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.AWAITING_CONFIRMATION)

    def test_buddy_cannot_review_preparation_task(self):
        assign_buddy(self.curator, self.p, self.buddy)
        task, _ = assign_task(self.curator, self.p, self.item1)
        submit_task(self.student, task)
        with self.assertRaises(PermissionDenied_):
            review_task(self.buddy, task, approve=True)
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.AWAITING_CONFIRMATION)

    def test_revise_requires_reason(self):
        task, _ = assign_task(self.curator, self.p, self.item1)
        submit_task(self.student, task)
        for bad in ("", "   "):
            with self.assertRaises(ValueError):
                review_task(self.curator, task, approve=False, comment=bad)
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.AWAITING_CONFIRMATION)
        self.assertIsNone(task.reviewed_by)

    def test_revise_saves_reason(self):
        task, _ = assign_task(self.curator, self.p, self.item1)
        submit_task(self.student, task)
        review_task(self.curator, task, approve=False,
                    comment="  Исправить дату  ")
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.NEEDS_REVISION)
        self.assertEqual(task.review_comment, "Исправить дату")
        self.assertEqual(task.reviewed_by, self.curator)
        self.assertIsNotNone(task.reviewed_at)

    def test_review_writes_audit_event(self):
        task, _ = assign_task(self.curator, self.p, self.item1)
        submit_task(self.student, task)
        review_task(self.curator, task, approve=True)
        self.assertEqual(
            AuditEvent.objects.filter(
                operation="task.check", object_id=str(task.pk)).count(), 1)

    def test_review_recalculates_reminders(self):
        task, _ = assign_task(self.curator, self.p, self.item1)
        submit_task(self.student, task)
        with patch("exchange.services.recalculate_reminders") as recalc:
            review_task(self.curator, task, approve=True)
        recalc.assert_called_once_with(task.pk)

    # сквозной сценарий через веб

    def test_web_submit_and_review_roundtrip(self):
        task, _ = assign_task(self.curator, self.p, self.item1)
        self.client.force_login(self.student)
        response = self.client.post(f"/exchange/tasks/{task.pk}/submit/",
                                    {"comment": "готово"})
        self.assertEqual(response.status_code, 302)
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.AWAITING_CONFIRMATION)
        self.client.force_login(self.curator)
        response = self.client.post(f"/exchange/tasks/{task.pk}/review/",
                                    {"decision": "confirm", "comment": ""})
        self.assertEqual(response.status_code, 302)
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.CONFIRMED)
        self.assertEqual(task.reviewed_by, self.curator)

    def test_web_revise_without_reason_shows_form_error(self):
        task, _ = assign_task(self.curator, self.p, self.item1)
        submit_task(self.student, task)
        self.client.force_login(self.curator)
        response = self.client.post(f"/exchange/tasks/{task.pk}/review/",
                                    {"decision": "revise", "comment": "  "})
        self.assertEqual(response.status_code, 200)  # форма с ошибкой
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.AWAITING_CONFIRMATION)


class StageProgressTests(TestCase):
    """прогресс по этапам, архив прежнего этапа в статистике."""

    def setUp(self):
        self.u1 = University.objects.create(name="Вуз А")
        self.u2 = University.objects.create(name="Вуз Б")
        self.route = ExchangeRoute.objects.create(
            name="А—Б", from_university=self.u1, to_university=self.u2)
        self.prep_items = [
            ChecklistItem.objects.create(
                route=self.route, stage=Stage.PREPARATION,
                title=f"П{i}", display_order=i)
            for i in range(1, 6)]
        self.stay_items = [
            ChecklistItem.objects.create(
                route=self.route, stage=Stage.STAY,
                title=f"С{i}", display_order=i)
            for i in range(1, 5)]
        self.curator = user("c@ex.com", User.Role.CURATOR)
        self.student = user("s@ex.com", User.Role.STUDENT)
        self.p = ExchangeParticipation.objects.create(
            student=self.student, curator=self.curator, route=self.route)

    def _confirm(self, task):
        submit_task(self.student, task)
        review_task(self.curator, PersonalTask.objects.get(pk=task.pk),
                    approve=True)

    def test_progress_per_stage(self):
        for item in self.prep_items:
            assign_task(self.curator, self.p, item)
        prep_tasks = list(PersonalTask.objects.order_by("id"))
        self._confirm(prep_tasks[0])
        self._confirm(prep_tasks[1])
        stats = stage_progress(self.p)
        self.assertEqual(stats[Stage.PREPARATION]["percent"], 40)   # 2 из 5
        self.assertEqual(stats[Stage.PREPARATION]["confirmed"], 2)
        self.assertEqual(stats[Stage.STAY]["percent"], 0)
        self.assertEqual(stats[Stage.STAY]["total"], 0)             # не назначены

    def test_progress_empty_stage_zero(self):
        stats = stage_progress(self.p)
        for stage in Stage.values:
            self.assertEqual(stats[stage]["percent"], 0)
            self.assertEqual(stats[stage]["total"], 0)

    def test_awaiting_and_overdue_counted_separately(self):
        t1, _ = assign_task(self.curator, self.p, self.prep_items[0])
        t2, _ = assign_task(self.curator, self.p, self.prep_items[1],
                            timezone.now() + timedelta(days=3))
        submit_task(self.student, t1)          # на проверке
        PersonalTask.objects.filter(pk=t2.pk).update(
            due_at=timezone.now() - timedelta(hours=1))  # просрочена
        stats = stage_progress(self.p)
        row = stats[Stage.PREPARATION]
        self.assertEqual(row["confirmed"], 0)  # отметка студента не даёт confirmed
        self.assertEqual(row["awaiting"], 1)
        self.assertEqual(row["overdue"], 1)

    def test_advance_stage_archives_previous_and_keeps_stats(self):
        for item in self.prep_items:
            assign_task(self.curator, self.p, item)
        prep_tasks = list(PersonalTask.objects.order_by("id"))
        self._confirm(prep_tasks[0])
        self._confirm(prep_tasks[1])
        advance_stage(self.curator, self.p)
        self.p.refresh_from_db()
        self.assertEqual(self.p.current_stage, Stage.STAY)
        # задачи preparation заархивированы
        self.assertEqual(
            PersonalTask.objects.filter(
                item__stage=Stage.PREPARATION, is_archived=True).count(), 5)
        # их статистика сохранена
        self.assertEqual(stage_progress(self.p)[Stage.PREPARATION]["percent"], 40)
        # студенту показываются только задачи stay (пока пусто)
        self.assertEqual(
            list(tasks_for_participation(self.student, self.p)), [])
        

class BuddyLifecycleTests(TestCase):
    """назначение, замена, завершение buddy."""

    def setUp(self):
        self.u1 = University.objects.create(name="Вуз А")
        self.u2 = University.objects.create(name="Вуз Б")
        self.route = ExchangeRoute.objects.create(
            name="А—Б", from_university=self.u1, to_university=self.u2)
        self.item_stay = ChecklistItem.objects.create(
            route=self.route, stage=Stage.STAY, title="Регистрация", display_order=1)
        self.curator = user("c@ex.com", User.Role.CURATOR)
        self.student = user("s@ex.com", User.Role.STUDENT)
        self.b1 = user("b1@ex.com", User.Role.BUDDY)
        self.b2 = user("b2@ex.com", User.Role.BUDDY)
        self.p = ExchangeParticipation.objects.create(
            student=self.student, curator=self.curator, route=self.route)

    def test_reassign_same_buddy_is_idempotent(self):
        a1 = assign_buddy(self.curator, self.p, self.b1)
        a2 = assign_buddy(self.curator, self.p, self.b1)  # повтор формы
        self.assertEqual(a1.pk, a2.pk)
        self.assertEqual(BuddyAssignment.objects.count(), 1)
        self.assertIsNone(a2.ended_at)

    def test_replacement_is_atomic_on_failure(self):
        """Сбой создания нового назначения сохраняет прежнее действующим."""
        a1 = assign_buddy(self.curator, self.p, self.b1)
        with patch("exchange.services.BuddyAssignment.objects.create",
                   side_effect=RuntimeError("db down")):
            with self.assertRaises(RuntimeError):
                assign_buddy(self.curator, self.p, self.b2)
        a1.refresh_from_db()
        self.assertIsNone(a1.ended_at)  # прежнее назначение действует
        self.assertEqual(
            BuddyAssignment.objects.filter(
                participation=self.p, ended_at__isnull=True).count(), 1)

    def test_end_assignment_idempotent_and_audited(self):
        assignment = assign_buddy(self.curator, self.p, self.b1)
        stale_assignment = BuddyAssignment.objects.get(pk=assignment.pk)

        end_assignment(self.curator, assignment)
        first_ended_at = assignment.ended_at
        self.assertIsNotNone(first_ended_at)

        end_assignment(self.curator, stale_assignment)

        assignment.refresh_from_db()
        self.assertEqual(assignment.ended_at, first_ended_at)
        self.assertEqual(stale_assignment.ended_at, first_ended_at)
        self.assertEqual(
            AuditEvent.objects.filter(operation="buddy.assign").count(), 1,
        )
        self.assertEqual(
            AuditEvent.objects.filter(operation="buddy.end").count(), 1,
        )

    def test_ended_at_not_before_assigned_at(self):
        a1 = assign_buddy(self.curator, self.p, self.b1)
        end_assignment(self.curator, a1)
        self.assertGreaterEqual(a1.ended_at, a1.assigned_at)

    def test_rights_revoked_on_next_request(self):
        """TC-34-02: buddy открыл форму, назначение завершили — операция
        отклоняется по актуальным правам."""
        a1 = assign_buddy(self.curator, self.p, self.b1)
        self.p.current_stage = Stage.STAY
        self.p.save(update_fields=["current_stage"])
        task, _ = assign_task(self.b1, self.p, self.item_stay)
        submit_task(self.student, task)
        end_assignment(self.curator, a1)
        # buddy повторно отправляет сохранённую форму — уже без прав
        with self.assertRaises(PermissionDenied_):
            review_task(self.b1, task, approve=True)

    def test_historical_reviewer_survives_stage_change(self):
        """reviewed_by задачи этапа 2 остаётся buddy после
        перехода на этап 3 и завершения назначения."""
        a1 = assign_buddy(self.curator, self.p, self.b1)
        self.p.current_stage = Stage.STAY
        self.p.save(update_fields=["current_stage"])
        task, _ = assign_task(self.b1, self.p, self.item_stay)
        submit_task(self.student, task)
        review_task(self.b1, PersonalTask.objects.get(pk=task.pk), approve=True)
        advance_stage(self.curator, self.p)   # -> return
        end_assignment(self.curator, a1)
        task.refresh_from_db()
        self.assertEqual(task.status, TaskStatus.CONFIRMED)
        self.assertEqual(task.reviewed_by, self.b1)  # автор решения сохранён
        self.assertTrue(task.is_archived)

    def test_cannot_assign_to_completed_participation(self):
        self.p.is_completed = True
        self.p.save(update_fields=["is_completed"])
        with self.assertRaises((PermissionDenied_, ValueError)):
            assign_buddy(self.curator, self.p, self.b1)

    def test_cannot_assign_inactive_or_unapproved_buddy(self):
        inactive = user("bi@ex.com", User.Role.BUDDY)
        inactive.is_active = False
        inactive.save(update_fields=["is_active"])
        unapproved = user("bu@ex.com", User.Role.BUDDY, approved=False)
        for bad in (inactive, unapproved):
            with self.assertRaises(ValueError):
                assign_buddy(self.curator, self.p, bad)


class MyBuddyPageTests(TestCase):
    """страница «Мой Buddy» студента."""

    def setUp(self):
        self.u1 = University.objects.create(name="Вуз А")
        self.u2 = University.objects.create(name="Вуз Б")
        self.route = ExchangeRoute.objects.create(
            name="А—Б", from_university=self.u1, to_university=self.u2)
        self.curator = user("c@ex.com", User.Role.CURATOR)
        self.student = user("s@ex.com", User.Role.STUDENT)
        self.buddy = user("b@ex.com", User.Role.BUDDY)
        self.p = ExchangeParticipation.objects.create(
            student=self.student, curator=self.curator, route=self.route)

    def test_shows_current_buddy_with_profile(self):
        BuddyProfile.objects.create(
            user=self.buddy, contact_type="Telegram",
            contact_value="@buddy", language="RU/EN",
            responsible_time="будни 10:00–19:00",
            role_boundaries="Быт и адаптация, документы — куратор")
        assign_buddy(self.curator, self.p, self.buddy)
        self.client.force_login(self.student)
        response = self.client.get("/exchange/my-buddy/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["buddy"], self.buddy)
        self.assertContains(response, "@buddy")
        self.assertContains(response, "будни 10:00–19:00")

    def test_shows_new_buddy_after_replacement(self):
        assign_buddy(self.curator, self.p, self.buddy)
        b2 = user("b2@ex.com", User.Role.BUDDY)
        assign_buddy(self.curator, self.p, b2)
        self.client.force_login(self.student)
        response = self.client.get("/exchange/my-buddy/")
        self.assertEqual(response.context["buddy"], b2)  # не завершённый 201

    def test_no_buddy_shows_reason_and_curator_contact(self):
        self.client.force_login(self.student)
        response = self.client.get("/exchange/my-buddy/")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["buddy"])
        self.assertContains(response, "не назначен")
        self.assertContains(response, self.curator.email)

    def test_inactive_buddy_shows_unavailable(self):
        assign_buddy(self.curator, self.p, self.buddy)
        self.buddy.is_active = False
        self.buddy.save(update_fields=["is_active"])
        self.client.force_login(self.student)
        response = self.client.get("/exchange/my-buddy/")
        self.assertIsNone(response.context["buddy"])
        self.assertContains(response, "недоступен")
        self.assertContains(response, self.curator.email)


class SharedItemBuddyRightsTests(TestCase):
    """buddy правит пункты этапа stay маршрутов подопечных."""

    def setUp(self):
        self.u1 = University.objects.create(name="Вуз А")
        self.u2 = University.objects.create(name="Вуз Б")
        self.u3 = University.objects.create(name="Вуз В")
        self.route = ExchangeRoute.objects.create(
            name="А—Б", from_university=self.u1, to_university=self.u2)
        self.other_route = ExchangeRoute.objects.create(
            name="А—В", from_university=self.u1, to_university=self.u3)
        self.item_prep = ChecklistItem.objects.create(
            route=self.route, stage=Stage.PREPARATION, title="Паспорт", display_order=1)
        self.item_stay = ChecklistItem.objects.create(
            route=self.route, stage=Stage.STAY, title="Регистрация", display_order=1)
        self.curator = user("c@ex.com", User.Role.CURATOR)
        self.student = user("s@ex.com", User.Role.STUDENT)
        self.buddy = user("b@ex.com", User.Role.BUDDY)
        self.p = ExchangeParticipation.objects.create(
            student=self.student, curator=self.curator, route=self.route)

    def test_buddy_edits_stay_item_on_ward_route(self):
        assign_buddy(self.curator, self.p, self.buddy)
        self.assertTrue(can_edit_shared_item(self.buddy, self.item_stay))
        self.assertTrue(can_create_shared_item(self.buddy, self.route))

    def test_buddy_cannot_touch_prep_item_or_foreign_route(self):
        assign_buddy(self.curator, self.p, self.buddy)
        self.assertFalse(can_edit_shared_item(self.buddy, self.item_prep))
        self.assertFalse(can_create_shared_item(self.buddy, self.other_route))

    def test_buddy_create_forces_stay_stage(self):
        assign_buddy(self.curator, self.p, self.buddy)
        self.client.force_login(self.buddy)
        response = self.client.post(
            f"/exchange/routes/{self.route.pk}/items/create/",
            {"title": "Симка", "stage": Stage.PREPARATION,  # попытка подмены
             "display_order": 5})
        self.assertEqual(response.status_code, 302)
        item = ChecklistItem.objects.get(title="Симка")
        self.assertEqual(item.stage, Stage.STAY)  # этап не подменить

    def test_rights_end_with_assignment(self):
        a1 = assign_buddy(self.curator, self.p, self.buddy)
        end_assignment(self.curator, a1)
        self.assertFalse(can_edit_shared_item(self.buddy, self.item_stay))

    def test_rights_stay_with_another_ward_on_same_route(self):
        """право сохраняется при другом действующем подопечном
        этого маршрута."""
        student2 = user("s2@ex.com", User.Role.STUDENT)
        p2 = ExchangeParticipation.objects.create(
            student=student2, curator=self.curator, route=self.route)
        a1 = assign_buddy(self.curator, self.p, self.buddy)
        assign_buddy(self.curator, p2, self.buddy)
        end_assignment(self.curator, a1)  # первый подопечный снят
        self.assertTrue(can_edit_shared_item(self.buddy, self.item_stay))

    def test_buddy_sees_route_detail_but_not_archive(self):
        assign_buddy(self.curator, self.p, self.buddy)
        self.client.force_login(self.buddy)
        response = self.client.get(f"/exchange/routes/{self.route.pk}/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Регистрация")
        self.assertNotContains(response, "Архивировать")

    def test_buddy_cannot_open_foreign_route(self):
        self.client.force_login(self.buddy)
        response = self.client.get(f"/exchange/routes/{self.route.pk}/")
        self.assertEqual(response.status_code, 403)

    def test_buddy_wards_page_lists_only_active(self):
        a1 = assign_buddy(self.curator, self.p, self.buddy)
        student2 = user("s2@ex.com", User.Role.STUDENT)
        p2 = ExchangeParticipation.objects.create(
            student=student2, curator=self.curator, route=self.other_route)
        assign_buddy(self.curator, p2, self.buddy)
        end_assignment(self.curator, a1)
        self.client.force_login(self.buddy)
        response = self.client.get("/exchange/wards/")
        wards = [w.participation_id for w in response.context["wards"]]
        self.assertEqual(wards, [p2.pk])


class ProfileGateTests(TestCase):
    """незаполненная анкета закрывает задачи студента."""

    def setUp(self):
        self.u1 = University.objects.create(name="Вуз А")
        self.u2 = University.objects.create(name="Вуз Б")
        self.route = ExchangeRoute.objects.create(
            name="А—Б", from_university=self.u1, to_university=self.u2)
        self.item = ChecklistItem.objects.create(
            route=self.route, stage=Stage.PREPARATION, title="Паспорт", display_order=1)
        self.curator = user("c@ex.com", User.Role.CURATOR)
        # анкета не заполнена: full_name пуст
        self.student = user("s@ex.com", User.Role.STUDENT, full_name="")
        self.student.email_verified = True
        self.student.save(update_fields=["email_verified"])
        self.p = ExchangeParticipation.objects.create(
            student=self.student, curator=self.curator, route=self.route)
        self.task, _ = assign_task(self.curator, self.p, self.item)

    def test_task_list_redirects_to_profile(self):
        self.client.force_login(self.student)
        response = self.client.get("/exchange/tasks/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/profile/student/", response.url)

    def test_direct_task_url_denied(self):
        self.client.force_login(self.student)
        response = self.client.get(f"/exchange/tasks/{self.task.pk}/")
        self.assertEqual(response.status_code, 403)

    def test_submit_denied(self):
        with self.assertRaises(PermissionDenied_):
            submit_task(self.student, self.task)
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, TaskStatus.PENDING)

    def test_completed_profile_restores_access(self):
        self.student.full_name = "Иван Студентов"
        self.student.save(update_fields=["full_name"])
        self.client.force_login(self.student)
        response = self.client.get(f"/exchange/tasks/{self.task.pk}/")
        self.assertEqual(response.status_code, 200)



# архивирование этапов, инструкции, поиск помощи

from django.test import override_settings

from .models import (HelpRouting, Instruction, InstructionStatus,
                     ProblemCategory, ResponsibleContact)
from .services import (ai_knowledge_context, archive_instruction,
                       change_stage, complete_exchange,
                       help_entries, mark_contact_verified,
                       mark_instruction_verified, publish_instruction,
                       published_instructions, save_category, save_contact,
                       save_help_routing, save_instruction)


class StageChangeServiceTests(TestCase):
    """Единая смена этапа: архивирование, аудит stage.change."""

    def setUp(self):
        self.u1 = University.objects.create(name="Вуз А")
        self.u2 = University.objects.create(name="Вуз Б")
        self.route = ExchangeRoute.objects.create(
            name="А—Б", from_university=self.u1, to_university=self.u2)
        self.item_p = ChecklistItem.objects.create(
            route=self.route, stage=Stage.PREPARATION, title="П1",
            display_order=1)
        self.item_s = ChecklistItem.objects.create(
            route=self.route, stage=Stage.STAY, title="С1", display_order=1)
        self.curator = user("c@ex.com", User.Role.CURATOR)
        self.other_curator = user("c2@ex.com", User.Role.CURATOR)
        self.student = user("s@ex.com", User.Role.STUDENT)
        self.buddy = user("b@ex.com", User.Role.BUDDY)
        self.p = ExchangeParticipation.objects.create(
            student=self.student, curator=self.curator, route=self.route)
        # stay-задачи назначает только действующий buddy
        assign_buddy(self.curator, self.p, self.buddy)

    def test_change_stage_archives_old_and_writes_audit(self):
        task_p, _ = assign_task(self.curator, self.p, self.item_p)
        change_stage(self.curator, self.p, Stage.STAY)
        task_p.refresh_from_db()
        self.assertTrue(task_p.is_archived)  # задачи прежнего этапа в архиве
        event = AuditEvent.objects.get(operation="stage.change")
        self.assertEqual(event.object_type, "participation")
        self.assertEqual(event.object_id, str(self.p.pk))
        self.assertEqual(event.reason_code, "from_1_to_2")
        self.assertEqual(event.actor_id, self.curator.id)
        # задача нового этапа не архивируется при дальнейших переходах
        # чужого этапа, а архивируется при своём
        self.p.refresh_from_db()  # assign_task проверяет этап до перечитывания
        task_s, _ = assign_task(self.buddy, self.p, self.item_s)
        change_stage(self.curator, self.p, Stage.RETURN)
        task_s.refresh_from_db()
        task_p.refresh_from_db()
        self.assertTrue(task_s.is_archived)
        self.assertTrue(task_p.is_archived)
        self.assertEqual(
            AuditEvent.objects.filter(operation="stage.change").count(), 2)

    def test_change_stage_same_stage_is_noop(self):
        change_stage(self.curator, self.p, Stage.PREPARATION)
        self.assertFalse(
            AuditEvent.objects.filter(operation="stage.change").exists())

    def test_change_stage_jump_archives_intermediate(self):
        task_p, _ = assign_task(self.curator, self.p, self.item_p)
        change_stage(self.curator, self.p, Stage.RETURN)  # скачок 1→3
        task_p.refresh_from_db()
        self.assertTrue(task_p.is_archived)
        self.assertEqual(
            AuditEvent.objects.get(operation="stage.change").reason_code,
            "from_1_to_3")

    def test_change_stage_forbidden_for_foreign_curator(self):
        with self.assertRaises(PermissionDenied_):
            change_stage(self.other_curator, self.p, Stage.STAY)

    def test_change_stage_unknown_stage_rejected(self):
        with self.assertRaises(ValueError):
            change_stage(self.curator, self.p, 99)

    def test_participation_edit_cannot_change_stage(self):
        """Поле этапа в форме заблокировано: произвольная смена этапа
        (и архивирование задач) через редактирование невозможны —
        только перевод кнопкой, идущей через сервис."""
        task_p, _ = assign_task(self.curator, self.p, self.item_p)
        self.client.force_login(self.curator)
        response = self.client.post(
            f"/exchange/participations/{self.p.id}/edit/",
            {"route": self.route.id, "current_stage": Stage.STAY})
        self.assertEqual(response.status_code, 302)
        task_p.refresh_from_db()
        self.p.refresh_from_db()
        self.assertFalse(task_p.is_archived)
        self.assertEqual(self.p.current_stage, Stage.PREPARATION)
        self.assertFalse(
            AuditEvent.objects.filter(operation="stage.change").exists())

    def test_participation_advance_view_archives_and_audits(self):
        """Кнопка перевода этапа идёт через change_stage: архив + аудит."""
        task_p, _ = assign_task(self.curator, self.p, self.item_p)
        self.client.force_login(self.curator)
        response = self.client.post(
            f"/exchange/participations/{self.p.id}/advance/")
        self.assertEqual(response.status_code, 302)
        task_p.refresh_from_db()
        self.assertTrue(task_p.is_archived)
        self.assertEqual(
            AuditEvent.objects.get(operation="stage.change").reason_code,
            "from_1_to_2")

    def test_complete_exchange_archives_all_tasks(self):
        task_p, _ = assign_task(self.curator, self.p, self.item_p)
        change_stage(self.curator, self.p, Stage.STAY)
        self.p.refresh_from_db()  # assign_task проверяет этап до перечитывания
        task_s, _ = assign_task(self.buddy, self.p, self.item_s)
        complete_exchange(self.curator, self.p)
        task_p.refresh_from_db()
        task_s.refresh_from_db()
        self.assertTrue(task_p.is_archived)
        self.assertTrue(task_s.is_archived)

    def test_only_newly_archived_tasks_recalculate_reminders(self):
        task_p, _ = assign_task(self.curator, self.p, self.item_p)
        with patch("exchange.services.recalculate_reminders") as recalc:
            change_stage(self.curator, self.p, Stage.STAY)
            recalc.assert_called_once_with(task_p.pk)

        task_p.refresh_from_db()
        archived_at = task_p.updated_at
        self.p.refresh_from_db()
        task_s, _ = assign_task(self.buddy, self.p, self.item_s)
        with patch("exchange.services.recalculate_reminders") as recalc:
            complete_exchange(self.curator, self.p)
            recalc.assert_called_once_with(task_s.pk)

        task_p.refresh_from_db()
        task_s.refresh_from_db()
        self.assertTrue(task_p.is_archived)
        self.assertTrue(task_s.is_archived)
        self.assertEqual(task_p.updated_at, archived_at)

    def test_complete_exchange_schedules_cleanup_once(self):
        stale_participation = ExchangeParticipation.objects.get(pk=self.p.pk)

        completed = complete_exchange(self.curator, self.p)
        first_completed_at = completed.completed_at

        with self.assertRaises(PermissionDenied_):
            complete_exchange(self.curator, stale_participation)

        self.p.refresh_from_db()
        self.assertTrue(self.p.is_completed)
        self.assertEqual(self.p.completed_at, first_completed_at)

        event = AuditEvent.objects.get(operation="privacy.cleanup_scheduled")
        self.assertEqual(event.object_type, "participation")
        self.assertEqual(event.object_id, str(self.p.pk))
        self.assertEqual(event.reason_code, "exchange_completed")
        self.assertEqual(event.actor_id, self.curator.id)

    def test_completed_exchange_rejects_changes_from_stale_instance(self):
        stale = ExchangeParticipation.objects.get(pk=self.p.pk)
        complete_exchange(self.curator, self.p)

        with self.assertRaises(PermissionDenied_):
            change_stage(self.curator, stale, Stage.STAY)

        with self.assertRaises(PermissionDenied_):
            change_route(self.curator, stale, self.route)


class InstructionServiceTests(TestCase):
    """Черновик/публикация/архив/перепроверка инструкций."""

    def setUp(self):
        self.u1 = University.objects.create(name="Вуз А")
        self.u2 = University.objects.create(name="Вуз Б")
        self.route = ExchangeRoute.objects.create(
            name="А—Б", from_university=self.u1, to_university=self.u2)
        self.curator = user("c@ex.com", User.Role.CURATOR)
        self.student = user("s@ex.com", User.Role.STUDENT)
        self.buddy = user("b@ex.com", User.Role.BUDDY)

    def _full(self, **kw):
        data = dict(route=self.route, title="Виза", body="Текст",
                    source="https://uni.example/visa",
                    verified_at=timezone.now())
        data.update(kw)
        return data

    def test_draft_saved_incomplete_and_hidden(self):
        """черновик без источника сохраняется, но не виден."""
        ins = save_instruction(self.curator, None, route=self.route,
                               title="Черновик", body="", source="",
                               verified_at=None)
        self.assertEqual(ins.status, InstructionStatus.DRAFT)
        self.assertEqual(published_instructions(self.route).count(), 0)
        self.assertEqual(
            published_instructions(self.route, for_ai=True).count(), 0)

    def test_publish_requires_complete_fields(self):
        """без даты проверки публикация отклоняется."""
        ins = save_instruction(self.curator, None, route=self.route,
                               title="Виза", body="Текст",
                               source="https://uni.example",
                               verified_at=None)
        with self.assertRaises(ValueError):
            publish_instruction(self.curator, ins)
        ins.refresh_from_db()
        self.assertEqual(ins.status, InstructionStatus.DRAFT)

    def test_publish_success_and_idempotent(self):
        ins = save_instruction(self.curator, None, **self._full())
        publish_instruction(self.curator, ins)
        ins.refresh_from_db()
        self.assertEqual(ins.status, InstructionStatus.PUBLISHED)
        publish_instruction(self.curator, ins)  # повтор не ошибка
        self.assertEqual(published_instructions(self.route).count(), 1)

    def test_archive_excludes_from_users_and_ai(self):
        """архивный материал исключён из подтверждённых ответов."""
        ins = save_instruction(self.curator, None, **self._full())
        publish_instruction(self.curator, ins)
        archive_instruction(self.curator, ins)
        self.assertEqual(published_instructions(self.route).count(), 0)
        self.assertEqual(
            published_instructions(self.route, for_ai=True).count(), 0)

    def test_archived_cannot_be_republished(self):
        ins = save_instruction(self.curator, None, **self._full())
        publish_instruction(self.curator, ins)
        archive_instruction(self.curator, ins)
        with self.assertRaises(ValueError):
            publish_instruction(self.curator, ins)

    def test_stale_logic_missing_date_and_period(self):
        """КП-49-1: нет даты — неактуально; период из настроек."""
        ins = save_instruction(self.curator, None, **self._full(
            verified_at=None))
        self.assertTrue(ins.is_stale())
        ins.verified_at = timezone.now() - timedelta(days=181)
        self.assertTrue(ins.is_stale())
        ins.verified_at = timezone.now() - timedelta(days=10)
        self.assertFalse(ins.is_stale())

    @override_settings(INSTRUCTION_REVIEW_PERIOD_DAYS=5)
    def test_stale_period_is_configurable(self):
        """период не зашит в коде — берётся из настроек."""
        ins = save_instruction(self.curator, None, **self._full(
            verified_at=timezone.now() - timedelta(days=6)))
        self.assertTrue(ins.is_stale())
        ins.verified_at = timezone.now() - timedelta(days=2)
        self.assertFalse(ins.is_stale())

    def test_stale_excluded_for_ai_but_shown_to_users(self):
        ins = save_instruction(self.curator, None, **self._full(
            verified_at=timezone.now() - timedelta(days=365)))
        publish_instruction(self.curator, ins)
        self.assertEqual(published_instructions(self.route).count(), 1)
        self.assertEqual(
            published_instructions(self.route, for_ai=True).count(), 0)

    def test_mark_verified_updates_date(self):
        ins = save_instruction(self.curator, None, **self._full(
            verified_at=timezone.now() - timedelta(days=365)))
        publish_instruction(self.curator, ins)
        mark_instruction_verified(self.curator, ins)
        ins.refresh_from_db()
        self.assertFalse(ins.is_stale())
        self.assertEqual(
            published_instructions(self.route, for_ai=True).count(), 1)

    def test_student_cannot_manage_instructions(self):
        with self.assertRaises(PermissionDenied_):
            save_instruction(self.student, None, **self._full())

    def test_edit_does_not_touch_task_deadlines(self):
        """редактирование инструкции не меняет сроки задач."""
        item = ChecklistItem.objects.create(
            route=self.route, stage=Stage.PREPARATION, title="П1",
            display_order=1)
        p = ExchangeParticipation.objects.create(
            student=self.student, curator=self.curator, route=self.route)
        due = timezone.now() + timedelta(days=5)
        task, _ = assign_task(self.curator, p, item, due_at=due)
        ins = save_instruction(self.curator, None, **self._full())
        save_instruction(self.curator, ins, route=self.route,
                         title="Виза 2", body="Новый текст",
                         source="https://uni.example/v2",
                         verified_at=timezone.now())
        task.refresh_from_db()
        self.assertEqual(task.due_at, due)

    def test_ai_knowledge_context_contract(self):
        """контекст для адаптера: строка с источниками и датами."""
        ins = save_instruction(self.curator, None, **self._full())
        publish_instruction(self.curator, ins)
        stale = save_instruction(self.curator, None, **self._full(
            title="Старая",
            verified_at=timezone.now() - timedelta(days=365)))
        publish_instruction(self.curator, stale)
        context = ai_knowledge_context(self.route)
        self.assertIsInstance(context, str)
        self.assertIn(f"[{ins.pk}]", context)          # id источника
        self.assertIn("https://uni.example/visa", context)
        self.assertIn("Проверено:", context)           # дата проверки
        self.assertIn("Текст", context)                # тело инструкции
        self.assertNotIn("Старая", context)  # просроченные отсечены
        self.assertLessEqual(len(context), 20000)      # лимит адаптера

    def test_ai_knowledge_context_empty_route_gives_empty_string(self):
        self.assertEqual(ai_knowledge_context(self.route), "")
        # адаптер на пустой контекст отвечает no_context -> UC-05

    def test_ai_knowledge_context_never_truncates_material(self):
        """слишком длинный материал пропускается целиком."""
        big = save_instruction(self.curator, None, **self._full(
            title="Большая", body="x" * 25000))
        publish_instruction(self.curator, big)
        small = save_instruction(self.curator, None,
                                 **self._full(title="Малая"))
        publish_instruction(self.curator, small)
        context = ai_knowledge_context(self.route)
        self.assertIn("Малая", context)
        self.assertNotIn("Большая", context)
        self.assertLessEqual(len(context), 20000)


class InstructionViewTests(TestCase):
    """Доступ к инструкциям: куратор управляет, студент/buddy читают."""

    def setUp(self):
        self.u1 = University.objects.create(name="Вуз А")
        self.u2 = University.objects.create(name="Вуз Б")
        self.route = ExchangeRoute.objects.create(
            name="А—Б", from_university=self.u1, to_university=self.u2)
        self.curator = user("c@ex.com", User.Role.CURATOR)
        self.student = user("s@ex.com", User.Role.STUDENT)
        self.buddy = user("b@ex.com", User.Role.BUDDY)
        self.outsider = user("o@ex.com", User.Role.STUDENT)
        self.p = ExchangeParticipation.objects.create(
            student=self.student, curator=self.curator, route=self.route)

    def _published(self, title="Виза", verified_at=None):
        ins = save_instruction(
            self.curator, None, route=self.route, title=title,
            body="Текст", source="https://uni.example",
            verified_at=verified_at or timezone.now())
        publish_instruction(self.curator, ins)
        return ins

    def test_student_sees_published_with_stale_warning(self):
        self._published()
        self._published(
            title="Старая",
            verified_at=timezone.now() - timedelta(days=365))
        self.client.force_login(self.student)
        response = self.client.get(
            f"/exchange/routes/{self.route.id}/instructions/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Виза")
        self.assertContains(response, "ожидает перепроверки")

    def test_draft_not_shown_to_student(self):
        save_instruction(self.curator, None, route=self.route,
                         title="Черновик", body="", source="",
                         verified_at=None)
        self.client.force_login(self.student)
        response = self.client.get(
            f"/exchange/routes/{self.route.id}/instructions/")
        self.assertNotContains(response, "Черновик")

    def test_outsider_student_forbidden(self):
        self.client.force_login(self.outsider)
        response = self.client.get(
            f"/exchange/routes/{self.route.id}/instructions/")
        self.assertEqual(response.status_code, 403)

    def test_buddy_with_ward_can_view(self):
        assign_buddy(self.curator, self.p, self.buddy)
        self._published()
        self.client.force_login(self.buddy)
        response = self.client.get(
            f"/exchange/routes/{self.route.id}/instructions/")
        self.assertEqual(response.status_code, 200)

    def test_student_cannot_open_manage_pages(self):
        self.client.force_login(self.student)
        response = self.client.get("/exchange/instructions/")
        self.assertEqual(response.status_code, 302)  # curator_required → home
    
    def test_review_due_lists_only_stale_instructions(self):
        """Страница перепроверки: просроченное видно, свежее — нет."""
        self._published(
            title="Старая",
            verified_at=timezone.now() - timedelta(days=365))
        self._published(title="Свежая")
        self.client.force_login(self.curator)
        response = self.client.get("/exchange/review-due/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Старая")
        self.assertNotContains(response, "Свежая")


class HelpRoutingServiceTests(TestCase):
    """Поиск помощи: приоритет, резерв куратора, проверка контакта."""

    def setUp(self):
        self.u1 = University.objects.create(name="Вуз А")
        self.u2 = University.objects.create(name="Вуз Б")
        self.route = ExchangeRoute.objects.create(
            name="А—Б", from_university=self.u1, to_university=self.u2)
        self.curator = user("c@ex.com", User.Role.CURATOR)
        self.student = user("s@ex.com", User.Role.STUDENT)
        self.cat = save_category(self.curator, None, name="Документы")
        self.other_cat = save_category(self.curator, None, name="Жильё")
        self.contact = save_contact(
            self.curator, None, name="Миграционная служба",
            contact_type="email", contact_value="mig@uni.example",
            responsibility="Визы и регистрация",
            work_schedule="Пн–Пт 10:00–17:00 MSK")

    def _verify(self, contact):
        mark_contact_verified(self.curator, contact)
        contact.refresh_from_db()

    def test_entries_ordered_by_priority(self):
        """TC-09-01: контакты показаны в заданном приоритете порядке."""
        self._verify(self.contact)
        second = save_contact(self.curator, None, name="Деканат",
                              contact_type="phone",
                              contact_value="+70000000000")
        self._verify(second)
        save_help_routing(self.curator, None, route=self.route,
                          category=self.cat, contact=self.contact,
                          first_steps="Написать письмо", priority=10)
        save_help_routing(self.curator, None, route=self.route,
                          category=self.cat, contact=second,
                          first_steps="Позвонить", priority=1)
        entries = help_entries(self.route, curator=self.curator)
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["contact"].name, "Деканат")
        self.assertEqual(entries[1]["contact"].name, "Миграционная служба")

    def test_unverified_contact_falls_back_to_curator(self):
        """TC-09-02: непроверенный контакт не представлен как подтверждённый;
        вместо него — резервный контакт куратора."""
        save_help_routing(self.curator, None, route=self.route,
                          category=self.cat, contact=self.contact,
                          first_steps="Шаги")
        entries = help_entries(self.route, curator=self.curator)
        self.assertEqual(len(entries), 1)
        self.assertTrue(entries[0]["is_fallback"])
        self.assertEqual(entries[0]["contact"]["contact_value"],
                         self.curator.email)

    def test_inactive_contact_falls_back(self):
        self._verify(self.contact)
        self.contact.is_active = False
        self.contact.save()
        save_help_routing(self.curator, None, route=self.route,
                          category=self.cat, contact=self.contact,
                          first_steps="Шаги")
        entries = help_entries(self.route, curator=self.curator)
        self.assertTrue(entries[0]["is_fallback"])

    def test_no_contact_no_curator_reports_unconfigured(self):
        save_help_routing(self.curator, None, route=self.route,
                          category=self.cat, contact=None,
                          first_steps="Шаги")
        entries = help_entries(self.route, curator=None)
        self.assertFalse(entries[0]["configured"])
        self.assertIsNone(entries[0]["contact"])

    def test_archived_routing_and_inactive_category_hidden(self):
        self._verify(self.contact)
        save_help_routing(self.curator, None, route=self.route,
                          category=self.cat, contact=self.contact,
                          first_steps="Шаги", is_archived=True)
        self.assertEqual(len(help_entries(self.route)), 0)
        self.cat.is_active = False
        self.cat.save()
        save_help_routing(self.curator, None, route=self.route,
                          category=self.other_cat, contact=self.contact,
                          first_steps="Шаги")
        entries = help_entries(self.route)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["category"].name, "Жильё")

    def test_duplicate_triple_rejected(self):
        """КП-32-2: дубликат действующей тройки не сохраняется."""
        save_help_routing(self.curator, None, route=self.route,
                          category=self.cat, contact=self.contact,
                          first_steps="Шаги")
        with self.assertRaises(ValueError):
            save_help_routing(self.curator, None, route=self.route,
                              category=self.cat, contact=self.contact,
                              first_steps="Другие шаги")

    def test_negative_priority_rejected(self):
        with self.assertRaises(ValueError):
            save_help_routing(self.curator, None, route=self.route,
                              category=self.cat, contact=self.contact,
                              first_steps="Шаги", priority=-1)

    def test_incomplete_contact_rejected(self):
        with self.assertRaises(ValueError):
            save_contact(self.curator, None, name="Служба",
                         contact_type="", contact_value="")

    def test_contact_verification_period_configurable(self):
        mark_contact_verified(self.curator, self.contact)
        self.contact.refresh_from_db()
        self.assertTrue(self.contact.is_verified())
        self.contact.verified_at = timezone.now() - timedelta(days=181)
        self.assertFalse(self.contact.is_verified())
        self.contact.verified_at = None
        self.assertFalse(self.contact.is_verified())

    def test_external_url_by_type(self):
        """FR-10.1: внешний переход строится по типу и значению."""
        self.assertEqual(self.contact.external_url(),
                         "mailto:mig@uni.example")
        tg = save_contact(self.curator, None, name="ТГ",
                          contact_type="telegram", contact_value="@unibot")
        self.assertEqual(tg.external_url(), "https://t.me/unibot")
        phone = save_contact(self.curator, None, name="Тел",
                             contact_type="phone", contact_value="+7111")
        self.assertEqual(phone.external_url(), "tel:+7111")


class HelpPageViewTests(TestCase):
    """Страница помощи: доступ и резервный контакт."""

    def setUp(self):
        self.u1 = University.objects.create(name="Вуз А")
        self.u2 = University.objects.create(name="Вуз Б")
        self.route = ExchangeRoute.objects.create(
            name="А—Б", from_university=self.u1, to_university=self.u2)
        self.curator = user("c@ex.com", User.Role.CURATOR)
        self.student = user("s@ex.com", User.Role.STUDENT)
        self.buddy = user("b@ex.com", User.Role.BUDDY)
        self.outsider = user("o@ex.com", User.Role.STUDENT)
        self.p = ExchangeParticipation.objects.create(
            student=self.student, curator=self.curator, route=self.route)
        self.cat = save_category(self.curator, None, name="Документы")
        self.contact = save_contact(
            self.curator, None, name="Миграционная служба",
            contact_type="email", contact_value="mig@uni.example",
            work_schedule="Пн–Пт 10:00–17:00 MSK")
        mark_contact_verified(self.curator, self.contact)
        save_help_routing(self.curator, None, route=self.route,
                          category=self.cat, contact=self.contact,
                          first_steps="Сначала написать письмо")

    def test_student_sees_contact_schedule_and_first_steps(self):
        """FR-09.2/10.2: первые действия, контакт, дата проверки, график."""
        self.client.force_login(self.student)
        response = self.client.get(
            f"/exchange/participations/{self.p.id}/help/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Миграционная служба")
        self.assertContains(response, "Сначала написать письмо")
        self.assertContains(response, "Пн–Пт 10:00–17:00 MSK")
        self.assertContains(response, "mailto:mig@uni.example")

    def test_my_help_redirects_to_own_participation(self):
        self.client.force_login(self.student)
        response = self.client.get("/exchange/help/")
        self.assertRedirects(
            response, f"/exchange/participations/{self.p.id}/help/")

    def test_active_buddy_can_open_help(self):
        assign_buddy(self.curator, self.p, self.buddy)
        self.client.force_login(self.buddy)
        response = self.client.get(
            f"/exchange/participations/{self.p.id}/help/")
        self.assertEqual(response.status_code, 200)

    def test_outsider_forbidden(self):
        self.client.force_login(self.outsider)
        response = self.client.get(
            f"/exchange/participations/{self.p.id}/help/")
        self.assertEqual(response.status_code, 403)

    def test_fallback_to_curator_shown(self):
        self.contact.is_active = False
        self.contact.save()
        self.client.force_login(self.student)
        response = self.client.get(
            f"/exchange/participations/{self.p.id}/help/")
        self.assertContains(response, "Резервный контакт")
        self.assertContains(response, self.curator.email)



# Отображение сроков в поясе вуза этапа

from zoneinfo import ZoneInfo

from .timezones import stage_zoneinfo, task_zoneinfo


class StageTimezoneTests(TestCase):
    """Сроки показываются и вводятся в поясе вуза этапа задачи:
    preparation/return — отправляющий вуз, stay — принимающий."""

    def setUp(self):
        clock = patch(
            "django.utils.timezone.now",
            return_value=timezone.datetime(
                2026, 12, 10, 12, 0, tzinfo=ZoneInfo("UTC"),
            ),
        )
        clock.start()
        self.addCleanup(clock.stop)

        self.u1 = University.objects.create(
            name="Вуз А", timezone="Europe/Moscow")      # UTC+3
        self.u2 = University.objects.create(
            name="Вуз Б", timezone="Asia/Shanghai")      # UTC+8
        self.route = ExchangeRoute.objects.create(
            name="А—Б", from_university=self.u1, to_university=self.u2)
        self.item_p = ChecklistItem.objects.create(
            route=self.route, stage=Stage.PREPARATION, title="П1",
            display_order=1)
        self.item_s = ChecklistItem.objects.create(
            route=self.route, stage=Stage.STAY, title="С1", display_order=1)
        self.curator = user("c@ex.com", User.Role.CURATOR)
        self.student = user("s@ex.com", User.Role.STUDENT)
        self.buddy = user("b@ex.com", User.Role.BUDDY)
        self.p = ExchangeParticipation.objects.create(
            student=self.student, curator=self.curator, route=self.route)
        assign_buddy(self.curator, self.p, self.buddy)
        # 20.12.2026 12:00 UTC = 15:00 в Москве = 20:00 в Шанхае
        self.due_utc = timezone.datetime(
            2026, 12, 20, 12, 0, tzinfo=ZoneInfo("UTC"))

    def test_stage_zoneinfo_mapping(self):
        self.assertEqual(stage_zoneinfo(self.route, Stage.PREPARATION).key,
                         "Europe/Moscow")
        self.assertEqual(stage_zoneinfo(self.route, Stage.STAY).key,
                         "Asia/Shanghai")
        self.assertEqual(stage_zoneinfo(self.route, Stage.RETURN).key,
                         "Europe/Moscow")

    def test_student_list_shows_from_university_tz_at_preparation(self):
        task, _ = assign_task(self.curator, self.p, self.item_p,
                              due_at=self.due_utc)
        self.client.force_login(self.student)
        response = self.client.get("/exchange/tasks/")
        self.assertContains(response, "20.12.2026 15:00")
        self.assertContains(response, "Europe/Moscow")

    def test_student_list_switches_to_host_university_tz_at_stay(self):
        change_stage(self.curator, self.p, Stage.STAY)
        self.p.refresh_from_db()
        task, _ = assign_task(self.buddy, self.p, self.item_s,
                              due_at=self.due_utc)
        self.client.force_login(self.student)
        response = self.client.get("/exchange/tasks/")
        self.assertContains(response, "20.12.2026 20:00")
        self.assertContains(response, "Asia/Shanghai")

    def test_curator_task_detail_uses_task_stage_tz(self):
        """Куратор без middleware: пояс подставляется поэлементно."""
        task, _ = assign_task(self.curator, self.p, self.item_p,
                              due_at=self.due_utc)
        self.client.force_login(self.curator)
        response = self.client.get(f"/exchange/tasks/{task.pk}/")
        self.assertContains(response, "20.12.2026 15:00")
        self.assertContains(response, "Europe/Moscow")

    def test_deadline_form_input_interpreted_in_stage_tz(self):
        """Buddy вводит срок stay-задачи — это время принимающего вуза."""
        change_stage(self.curator, self.p, Stage.STAY)
        self.p.refresh_from_db()
        task, _ = assign_task(self.buddy, self.p, self.item_s)
        self.client.force_login(self.buddy)
        response = self.client.post(
            f"/exchange/tasks/{task.pk}/deadline/",
            {"due_at": "2026-12-25T15:00"})
        self.assertEqual(response.status_code, 302)
        task.refresh_from_db()
        # 15:00 в Шанхае = 07:00 UTC
        self.assertEqual(
            task.due_at,
            timezone.datetime(2026, 12, 25, 7, 0, tzinfo=ZoneInfo("UTC")))

    def test_deadline_form_initial_rendered_in_stage_tz(self):
        task, _ = assign_task(self.curator, self.p, self.item_p,
                              due_at=self.due_utc)
        self.client.force_login(self.curator)
        response = self.client.get(f"/exchange/tasks/{task.pk}/deadline/")
        # куратор видит в поле московское время, а не UTC
        self.assertContains(response, 'value="2026-12-20T15:00"')
        self.assertContains(response, "Europe/Moscow")

    def test_assign_form_uses_current_stage_tz(self):
        """Назначение stay-задачи buddy: срок трактуется по вузу пребывания."""
        change_stage(self.curator, self.p, Stage.STAY)
        self.p.refresh_from_db()
        self.client.force_login(self.buddy)
        response = self.client.post(
            f"/exchange/participations/{self.p.id}/tasks/assign/",
            {"items": [self.item_s.pk], "due_at": "2026-12-25T15:00"})
        self.assertEqual(response.status_code, 302)
        task = PersonalTask.objects.get(participation=self.p,
                                        item=self.item_s)
        self.assertEqual(
            task.due_at,
            timezone.datetime(2026, 12, 25, 7, 0, tzinfo=ZoneInfo("UTC")))

    def test_deadline_email_shows_stage_tz_with_label(self):
        self.student.email_verified = True
        self.student.save(update_fields=["email_verified"])
        task, _ = assign_task(self.curator, self.p, self.item_p)
        set_task_deadline(self.curator, task, self.due_utc)
        body = mail.outbox[-1].body
        self.assertIn("20.12.2026 15:00", body)
        self.assertIn("Europe/Moscow", body)

class BuddyAssignmentNotificationTests(TestCase):
    """Письмо buddy о назначении: триггер, адресат, отсутствие дублей."""

    def setUp(self):
        self.u1 = University.objects.create(name="Вуз А")
        self.u2 = University.objects.create(name="Вуз Б")
        self.route = ExchangeRoute.objects.create(
            name="А—Б", from_university=self.u1, to_university=self.u2)
        self.curator = user("c-notify@ex.com", User.Role.CURATOR)
        self.student = user("s-notify@ex.com", User.Role.STUDENT)
        self.buddy = user("b-notify@ex.com", User.Role.BUDDY)
        self.p = ExchangeParticipation.objects.create(
            student=self.student, curator=self.curator, route=self.route)

    def _verify(self, account):
        account.email_verified = True
        account.save(update_fields=["email_verified"])

    def test_assign_buddy_emails_buddy_in_english(self):
        """Назначение отправляет buddy одно письмо на английском."""
        self._verify(self.buddy)
        with self.captureOnCommitCallbacks(execute=True):
            assign_buddy(self.curator, self.p, self.buddy)
        self.assertEqual(len(mail.outbox), 1)
        letter = mail.outbox[0]
        self.assertEqual(letter.to, [self.buddy.email])
        self.assertIn("assigned as a buddy", letter.subject)
        self.assertIn(self.student.full_name, letter.body)
        self.assertIn(self.route.name, letter.body)

    def test_repeat_assignment_sends_no_duplicate(self):
        """Повтор формы не создаёт второе письмо."""
        self._verify(self.buddy)
        with self.captureOnCommitCallbacks(execute=True):
            assign_buddy(self.curator, self.p, self.buddy)
            assign_buddy(self.curator, self.p, self.buddy)  # повтор формы
        self.assertEqual(len(mail.outbox), 1)

    def test_no_email_without_verified_email(self):
        """Без подтверждённой почты buddy письмо не уходит."""
        with self.captureOnCommitCallbacks(execute=True):
            assign_buddy(self.curator, self.p, self.buddy)
        self.assertEqual(len(mail.outbox), 0)

    def test_no_email_when_notifications_disabled(self):
        """Снятая галочка уведомлений отменяет письмо о назначении."""
        self._verify(self.buddy)
        self.buddy.notifications_enabled = False
        self.buddy.save(update_fields=["notifications_enabled"])
        with self.captureOnCommitCallbacks(execute=True):
            assign_buddy(self.curator, self.p, self.buddy)
        self.assertEqual(len(mail.outbox), 0)

    def test_no_email_after_privacy_consent_revoked(self):
        """Отзыв согласия на обработку данных останавливает письмо."""
        self._verify(self.buddy)
        self.buddy.consent_revoked_at = timezone.now()
        self.buddy.save(update_fields=["consent_revoked_at"])
        with self.captureOnCommitCallbacks(execute=True):
            assign_buddy(self.curator, self.p, self.buddy)
        self.assertEqual(len(mail.outbox), 0)

    def test_ended_assignment_sends_nothing(self):
        """Быстро заменённое назначение не шлёт письмо прежнему buddy."""
        self._verify(self.buddy)
        other = user("b2-notify@ex.com", User.Role.BUDDY)
        self._verify(other)
        with self.captureOnCommitCallbacks(execute=True):
            assign_buddy(self.curator, self.p, self.buddy)
            assign_buddy(self.curator, self.p, other)  # замена до отправки
        recipients = [letter.to[0] for letter in mail.outbox]
        self.assertEqual(recipients.count(self.buddy.email), 0)
        self.assertEqual(recipients.count(other.email), 1)
