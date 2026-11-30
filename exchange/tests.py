from django.db import IntegrityError
from django.test import TestCase

from accounts.models import StudentProfile, User
from .models import (BuddyAssignment, ExchangeParticipation, ExchangeRoute,
                     Stage, University)
from .services import assign_buddy


def user(email, role, approved=True, full_name="Тестовый Пользователь"):
    return User.objects.create_user(
        email=email, password="Passw0rd!", role=role, is_approved=approved,
        full_name=full_name)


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
        task, _ = assign_task(self.curator, self.p, self.item1, self.future)
        new_due = self.future + timedelta(days=3)
        set_task_deadline(self.curator, task, new_due)
        self.assertEqual(len(mail.outbox), 1)
        letter = mail.outbox[0]
        self.assertEqual(letter.to, [self.student.email])
        self.assertIn("Паспорт", letter.subject)
        # в письме уже новый срок и защищённая ссылка на карточку
        self.assertIn(timezone.localtime(new_due).strftime("%d.%m.%Y %H:%M"), letter.body)
        self.assertIn(f"/exchange/tasks/{task.pk}/", letter.body)

    def test_deadline_email_failure_keeps_saved_deadline(self):
        """Ошибка отправки не откатывает срок и отражается в аудите (FR-17 п. 4)."""
        task, _ = assign_task(self.curator, self.p, self.item1, self.future)
        new_due = self.future + timedelta(days=3)
        with patch("exchange.services.send_deadline_changed", side_effect=RuntimeError):
            set_task_deadline(self.curator, task, new_due)
        task.refresh_from_db()
        self.assertEqual(task.due_at, new_due)  # срок сохранён
        event = AuditEvent.objects.get(operation="deadline.change", result="error")
        self.assertEqual(event.reason_code, "mail_unknown")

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
        a1 = assign_buddy(self.curator, self.p, self.b1)
        end_assignment(self.curator, a1)
        ended_at = a1.ended_at
        end_assignment(self.curator, a1)  # повтор безопасен
        a1.refresh_from_db()
        self.assertEqual(a1.ended_at, ended_at)
        self.assertEqual(
            AuditEvent.objects.filter(operation="buddy.assign").count(), 1)
        self.assertEqual(
            AuditEvent.objects.filter(operation="buddy.end").count(), 1)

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