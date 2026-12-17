from io import StringIO

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from django.contrib.sessions.models import Session

from unittest.mock import patch

from .emails import MailResult, MailSendError

from .models import User

REGISTER_URL = reverse("auth:register_staff")
PENDING_URL = reverse("auth:pending")

VALID = {
    "full_name": "Тестовый Куратор",
    "email": "curator@example.com",
    "password": "Strong1!pass",
    "role": "curator",
    "consent_personal_data": "on",
}


class StaffRegistrationTests(TestCase):
    """Контракт C02: регистрация куратора/buddy."""

    def test_successful_registration_no_auto_access(self):
        """Позитивный сценарий: создан, но без автодоступа (FR-22, FR-27)."""
        response = self.client.post(REGISTER_URL, VALID)

        self.assertRedirects(response, "/auth/email/verify/")
        user = User.objects.get(email="curator@example.com")
        self.assertEqual(user.role, User.Role.CURATOR)
        self.assertEqual(user.full_name, "Тестовый Куратор")
        self.assertFalse(user.is_approved)       # ждёт ручного одобрения
        self.assertFalse(user.email_verified)    # подтверждение email — C03
        self.assertEqual(user.consent_version, settings.CONSENT_VERSION)
        self.assertIsNotNone(user.consented_at)
        # пароль захэширован, а не лежит открытым текстом
        self.assertNotEqual(user.password, VALID["password"])
        self.assertTrue(user.check_password(VALID["password"]))

    def test_no_auto_login_after_registration(self):
        """После регистрации пользователь НЕ залогинен."""
        self.client.post(REGISTER_URL, VALID)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_duplicate_email_rejected(self):
        """Повторный email не создаёт второй аккаунт (FR-22, D12)."""
        self.client.post(REGISTER_URL, VALID)
        # первый пользователь подтвердил почту — теперь email занят по-настоящему
        u = User.objects.get(email=VALID["email"])
        u.email_verified = True
        u.save()

        response = self.client.post(REGISTER_URL, {**VALID, "full_name": "Другой Человек"})

        self.assertEqual(User.objects.count(), 1)
        self.assertIn("уже зарегистрирован", response.content.decode())

    def test_role_substitution_rejected(self):
        """Подмена роли в POST не создаёт пользователя (FR-25)."""
        for bad_role in ("student", "admin", "superuser"):
            response = self.client.post(REGISTER_URL, {**VALID, "role": bad_role})
            self.assertEqual(User.objects.count(), 0, bad_role)
            # роль выбирается до формы; подмена — редирект на выбор роли
            self.assertEqual(response.status_code, 302)

    def test_role_mismatch_with_selected_form_rejected(self):
        """Роль в теле не совпадает с выбранной формой (FR-25)."""
        response = self.client.post(
            REGISTER_URL + "?role=curator", {**VALID, "role": "buddy"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(User.objects.count(), 0)

    def test_missing_consent_rejected(self):
        """Без согласия регистрация невозможна (FR-43)."""
        data = {k: v for k, v in VALID.items() if k != "consent_personal_data"}
        self.client.post(REGISTER_URL, data)
        self.assertEqual(User.objects.count(), 0)

    def test_weak_passwords_rejected(self):
        """Политика D01: короткий, кириллица, без цифры, без спецзнака."""
        weak = ["Sh1!", "Кириллица1!", "nodigits!!x", "NoSpecial123"]
        for password in weak:
            self.client.post(REGISTER_URL, {**VALID, "password": password})
            self.assertEqual(User.objects.count(), 0, password)


class ApproveUserCommandTests(TestCase):
    """Контракт C10: служебное одобрение/деактивация."""

    def setUp(self):
        self.user = User.objects.create_user(
            email="staff@example.com", password="Strong1!pass",
            full_name="Сотрудник", role=User.Role.BUDDY,
        )

    def call(self, *args):
        out = StringIO()
        call_command("approve_user", *args, stdout=out)
        return out.getvalue()

    def test_approve_records_executor_and_time(self):
        self.call("staff@example.com", "--by", "Иля", "--approve")
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_approved)
        self.assertEqual(self.user.approved_by, "Иля")
        self.assertIsNotNone(self.user.approved_at)

    def test_deactivate_blocks_user(self):
        self.call("staff@example.com", "--by", "Иля", "--approve")
        self.call("staff@example.com", "--by", "Иля", "--deactivate")
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_approved)
        self.assertFalse(self.user.is_active)

    def test_deactivation_invalidates_existing_session(self):
        self.user.email_verified = True
        self.user.save()

        self.call("staff@example.com", "--by", "Иля", "--approve")

        logged_in = self.client.login(
            email="staff@example.com",
            password="Strong1!pass",
        )
        self.assertTrue(logged_in)

        self.call("staff@example.com", "--by", "Иля", "--deactivate")

        response = self.client.get("/dashboard/")

        self.assertEqual(response.status_code, 302)
        self.assertIn("/auth/login", response.url)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_student_cannot_be_manually_approved(self):
        """Студент не проходит ручное одобрение (C10)."""
        student = User.objects.create_user(
            email="st@example.com", password="Strong1!pass",
            full_name="Студент", role=User.Role.STUDENT,
        )
        with self.assertRaises(CommandError):
            self.call("st@example.com", "--by", "Иля", "--approve")

    def test_unknown_email_rejected(self):
        with self.assertRaises(CommandError):
            self.call("ghost@example.com", "--by", "Иля", "--approve")


from datetime import timedelta

from django.core.cache import cache
from django.utils import timezone

from .models import AuditEvent, Invitation, OneTimeCode, User


def make_curator(email="curator@example.com"):
    """Одобренный куратор — владелец кодов приглашений."""
    curator = User.objects.create_user(
        email=email,
        password="Password1!",
        role=User.Role.CURATOR,
        is_approved=True,
    )
    curator.email_verified = True
    curator.save()
    return curator

def make_buddy(email="buddy@example.invalid"):
    """Синтетический одобренный Study-buddy."""
    buddy = User.objects.create_user(
        email=email,
        password="Password1!",
        role=User.Role.BUDDY,
        is_approved=True,
        full_name="Тестовый Study-buddy",
    )
    buddy.email_verified = True
    buddy.save()
    return buddy

def make_invitation(curator, code="TESTCODE1"):
    return Invitation.objects.create(
        code=code, curator=curator,
        expires_at=timezone.now() + timedelta(days=7),
    )


def make_student(email="student@example.com"):
    """Подтверждённый студент с заполненной анкетой."""
    user = User.objects.create_user(
        email=email, password="Password1!",
        role=User.Role.STUDENT, is_approved=True,
        full_name="Тестов Студент",
    )
    user.email_verified = True
    user.save()
    return user


class StudentRegistrationTests(TestCase):

    def test_invalid_invitation_code_rejected(self):
        make_invitation(make_curator())
        self.client.post("/auth/register/student/", {
            "invitation_code": "WRONGCODE",
            "email": "s@example.com",
            "password": "Password1!",
            "consent_personal_data": "on",
        })
        self.assertFalse(User.objects.filter(email="s@example.com").exists())

    def test_valid_code_creates_student_and_sends_code(self):
        make_invitation(make_curator())
        response = self.client.post("/auth/register/student/", {
            "invitation_code": "TESTCODE1",
            "email": "s@example.com",
            "password": "Password1!",
            "consent_personal_data": "on",
        })
        user = User.objects.get(email="s@example.com")
        self.assertEqual(user.role, User.Role.STUDENT)
        self.assertTrue(user.is_approved)        # студенту approve не нужен
        self.assertFalse(user.email_verified)    # но почту подтвердить надо
        self.assertTrue(OneTimeCode.objects.filter(
            user=user, purpose="email_verify",
        ).exists())

    def test_revoked_code_rejected(self):
        inv = make_invitation(make_curator())
        inv.is_revoked = True
        inv.save()
        self.client.post("/auth/register/student/", {
            "invitation_code": "TESTCODE1",
            "email": "s@example.com",
            "password": "Password1!",
            "consent_personal_data": "on",
        })
        self.assertFalse(User.objects.filter(email="s@example.com").exists())

    def test_student_is_linked_to_invitation_curator(self):
        curator = make_curator()
        make_invitation(curator)
        self.client.post("/auth/register/student/", {
            "invitation_code": "TESTCODE1",
            "email": "s@example.com",
            "password": "Password1!",
            "consent_personal_data": "on",
        })
        user = User.objects.get(email="s@example.com")
        self.assertEqual(user.student_profile.curator, curator)


class EmailVerificationTests(TestCase):

    def register_student(self):
        make_invitation(make_curator())
        self.client.post("/auth/register/student/", {
            "invitation_code": "TESTCODE1",
            "email": "s@example.com",
            "password": "Password1!",
            "consent_personal_data": "on",
        })
        return User.objects.get(email="s@example.com")

    def test_correct_code_verifies_email(self):
        user = self.register_student()
        code = OneTimeCode.objects.get(user=user, purpose="email_verify")
        self.client.post("/auth/email/verify/", {"code": code.code})
        user.refresh_from_db()
        self.assertTrue(user.email_verified)

    def test_code_dies_after_three_wrong_attempts(self):
        user = self.register_student()
        code = OneTimeCode.objects.get(user=user, purpose="email_verify")
        wrong = "000000" if code.code != "000000" else "000001"
        for _ in range(3):
            self.client.post("/auth/email/verify/", {"code": wrong})
        code.refresh_from_db()
        self.assertFalse(code.is_usable())       # код мёртв
        # даже правильный код больше не сработает
        self.client.post("/auth/email/verify/", {"code": code.code})
        user.refresh_from_db()
        self.assertFalse(user.email_verified)


class LoginLockoutTests(TestCase):

    def test_ten_failures_lock_login(self):
        make_student()
        for _ in range(10):
            self.client.post("/auth/login/", {
                "email": "student@example.com", "password": "WrongPass1!",
            })
        # теперь даже правильный пароль не пускает
        self.client.post("/auth/login/", {
            "email": "student@example.com", "password": "Password1!",
        })
        response = self.client.get("/dashboard/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/auth/login", response.url)  # не залогинен


class PasswordResetTests(TestCase):

    def test_request_creates_code_for_known_email_only(self):
        make_student()
        self.client.post("/auth/password/reset/request/",
                         {"email": "student@example.com"})
        self.assertTrue(OneTimeCode.objects.filter(
            purpose="password_reset",
        ).exists())

    def test_unknown_email_gives_same_answer_and_no_code(self):
        response = self.client.post("/auth/password/reset/request/",
                                    {"email": "nobody@example.com"})
        self.assertEqual(response.status_code, 302)  # тот же редирект, что и для реального
        self.assertFalse(OneTimeCode.objects.filter(
            purpose="password_reset",
        ).exists())

    def test_reset_changes_password_and_kills_sessions(self):
        user = make_student()
        self.client.login(email="student@example.com", password="Password1!")
        self.client.post("/auth/password/reset/request/",
                         {"email": "student@example.com"})
        code = OneTimeCode.objects.get(purpose="password_reset")
        # шаг 2: ввод кода — получаем «пропуск» на смену пароля
        self.client.post("/auth/password/reset/verify/", {"code": code.code})
        # шаг 3: новый пароль
        self.client.post("/auth/password/reset/confirm/", {
            "new_password": "N3wPass!word",
            "new_password_confirm": "N3wPass!word",
        })
        user.refresh_from_db()
        self.assertTrue(user.check_password("N3wPass!word"))
        # старая сессия умерла — кабинет снова ведёт на вход
        response = self.client.get("/dashboard/")
        self.assertIn("/auth/login", response.url)

    def test_reset_code_of_another_user_cannot_reset_password(self):
        target_user = make_student("target@example.invalid")
        other_user = make_student("other@example.invalid")

        # target запрашивает восстановление — в сессии его email
        self.client.post("/auth/password/reset/request/",
                         {"email": target_user.email})

        # подсовываем код, выпущенный для ДРУГОГО пользователя
        foreign_code = OneTimeCode.objects.create(
            user=other_user,
            purpose=OneTimeCode.Purpose.PASSWORD_RESET,
            code="654321",
            expires_at=timezone.now() + timedelta(minutes=10),
        )

        self.client.post("/auth/password/reset/verify/",
                         {"code": foreign_code.code})

        # «пропуск» на смену пароля не выдан
        self.assertNotIn("password_reset_grant", self.client.session)

        target_user.refresh_from_db()
        other_user.refresh_from_db()

        self.assertTrue(target_user.check_password("Password1!"))
        self.assertTrue(other_user.check_password("Password1!"))
        self.assertIsNone(foreign_code.used_at)

    def test_expired_reset_code_does_not_change_password(self):
        user = make_student("expired@example.invalid")

        self.client.post("/auth/password/reset/request/",
                         {"email": user.email})

        expired_code = OneTimeCode.objects.get(
            user=user,
            purpose=OneTimeCode.Purpose.PASSWORD_RESET,
        )
        expired_code.expires_at = timezone.now() - timedelta(seconds=1)
        expired_code.save(update_fields=["expires_at"])

        self.client.post("/auth/password/reset/verify/",
                         {"code": expired_code.code})

        self.assertNotIn("password_reset_grant", self.client.session)

        user.refresh_from_db()
        self.assertTrue(user.check_password("Password1!"))
        self.assertFalse(expired_code.is_usable())


class StudentProfileTests(TestCase):

    def test_student_without_fullname_redirected_to_profile(self):
        user = User.objects.create_user(
            email="s@example.com", password="Password1!",
            role=User.Role.STUDENT, is_approved=True,
        )
        user.email_verified = True
        user.save()
        self.client.login(email="s@example.com", password="Password1!")
        response = self.client.get("/dashboard/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/profile/student", response.url)

    def test_unverified_email_can_be_reused(self):
        User.objects.create_user(email="ghost@example.com", password="Password1!")
        self.client.post("/auth/register/staff/", {
            "full_name": "Новый Человек",
            "email": "ghost@example.com",
            "password": "N3wPass!word",
            "role": "buddy",
            "consent_personal_data": "on",
        })
        self.assertEqual(User.objects.filter(email="ghost@example.com").count(), 1)
        self.assertEqual(
            User.objects.get(email="ghost@example.com").full_name, "Новый Человек",
        )

    def test_verified_email_stays_unique(self):
        u = User.objects.create_user(email="real@example.com", password="Password1!")
        u.email_verified = True
        u.save()
        response = self.client.post("/auth/register/staff/", {
            "full_name": "Самозванец",
            "email": "real@example.com",
            "password": "N3wPass!word",
            "role": "buddy",
            "consent_personal_data": "on",
        })
        self.assertContains(response, "уже зарегистрирован")

class ResendCodeTests(TestCase):
    """Повторная отправка кода подтверждения (D03-2)."""

    def setUp(self):
        self.user = make_student("resend@example.com")
        self.user.email_verified = False
        self.user.save(update_fields=["email_verified"])

        # Старый действующий код, «отправленный» достаточно давно,
        # чтобы не сработало ограничение частоты отправки.
        self.old_code = OneTimeCode.objects.create(
            user=self.user,
            purpose=OneTimeCode.Purpose.EMAIL_VERIFY,
            code="123456",
            expires_at=timezone.now() + timedelta(minutes=10),
        )
        OneTimeCode.objects.filter(pk=self.old_code.pk).update(
            created_at=timezone.now() - timedelta(seconds=61),
        )

        session = self.client.session
        session["pending_verify_user_id"] = self.user.pk
        session.save()

    def test_resend_sends_new_code(self):
        response = self.client.post("/auth/email/resend/")

        self.assertEqual(response.status_code, 302)
        self.assertIn("/auth/email/verify", response.url)

        latest = OneTimeCode.objects.filter(
            user=self.user,
            purpose=OneTimeCode.Purpose.EMAIL_VERIFY,
        ).order_by("-created_at", "-pk").first()
        self.assertNotEqual(latest.pk, self.old_code.pk)

    def test_resend_rate_limited(self):
        # код только что отправлен — повтор раньше чем через 60 сек запрещён
        OneTimeCode.objects.filter(pk=self.old_code.pk).update(
            created_at=timezone.now(),
        )

        response = self.client.post("/auth/email/resend/")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            OneTimeCode.objects.filter(
                user=self.user,
                purpose=OneTimeCode.Purpose.EMAIL_VERIFY,
            ).count(),
            1,  # новый код не создан
        )

    @patch(
        "accounts.codes.send_code_email_or_raise",
        side_effect=MailSendError(MailResult.REJECTED),
    )
    def test_mail_failure_keeps_old_code(self, send_mock):
        response = self.client.post("/auth/email/resend/")

        self.assertEqual(response.status_code, 302)
        # транзакция откатилась: новый код не сохранился, старый жив
        self.assertEqual(
            OneTimeCode.objects.filter(
                user=self.user,
                purpose=OneTimeCode.Purpose.EMAIL_VERIFY,
            ).count(),
            1,
        )
        self.old_code.refresh_from_db()
        self.assertIsNone(self.old_code.used_at)


class ApprovalRequestNotificationTests(TestCase):
    """FR-27: команда узнаёт о новом кураторе/buddy, ждущем одобрения."""

    TEAM = "team@example.invalid"

    def register_staff(self, role="curator", email="newbie@example.com"):
        self.client.post(
            reverse("auth:register_staff") + f"?role={role}",
            {
                "full_name": "Новый Сотрудник",
                "email": email,
                "password": "Password1!",
                "role": role,
                "consent_personal_data": "on",
            },
        )
        return User.objects.get(email=email)

    def verify_email(self, user):
        code = OneTimeCode.objects.get(user=user, purpose="email_verify")
        return self.client.post("/auth/email/verify/", {"code": code.code})

    @override_settings(TEAM_NOTIFICATIONS_EMAIL=TEAM)
    def test_verified_staff_triggers_team_notification(self):
        user = self.register_staff(role="buddy")
        mail.outbox.clear()  # письмо с кодом нас не интересует

        response = self.verify_email(user)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)
        letter = mail.outbox[0]
        self.assertEqual(letter.to, [self.TEAM])
        self.assertIn(user.email, letter.body)
        self.assertIn("approve_user", letter.body)
        self.assertTrue(
            AuditEvent.objects.filter(
                operation="auth.approval_requested",
                result="success",
            ).exists()
        )

    @override_settings(TEAM_NOTIFICATIONS_EMAIL=TEAM)
    def test_unverified_staff_does_not_trigger_notification(self):
        self.register_staff()

        self.assertFalse(
            any(self.TEAM in letter.to for letter in mail.outbox)
        )

    @override_settings(TEAM_NOTIFICATIONS_EMAIL=TEAM)
    def test_student_verification_does_not_notify_team(self):
        make_invitation(make_curator())
        self.client.post("/auth/register/student/", {
            "invitation_code": "TESTCODE1",
            "email": "s@example.com",
            "password": "Password1!",
            "consent_personal_data": "on",
        })
        user = User.objects.get(email="s@example.com")
        mail.outbox.clear()

        self.verify_email(user)

        self.assertEqual(len(mail.outbox), 0)


class StudentNotificationSettingsTests(TestCase):
    """timezone/email сохраняются только с серверной проверкой."""

    def setUp(self):
        self.user = User.objects.create_user(
            email="s@ex.com", password="Strong1!pass",
            full_name="Тест", role=User.Role.STUDENT,
            is_approved=True)

    def _post(self, **overrides):
        data = {"full_name": "Тест",
                "notification_channel": "email",
                "notification_address": "",
                "notification_timezone": ""}
        data.update(overrides)
        self.client.force_login(self.user)
        return self.client.post("/profile/student/", data)

    def test_saves_valid_settings(self):
        response = self._post(notification_timezone="Europe/Moscow",
                              notification_address="notify@ex.com")
        self.assertEqual(response.status_code, 302)
        self.user.refresh_from_db()
        self.assertEqual(self.user.notification_timezone, "europe/moscow")
        self.assertEqual(self.user.notification_channel, "email")
        self.assertEqual(self.user.notification_address, "notify@ex.com")

    def test_invalid_timezone_rejected(self):
        response = self._post(notification_timezone="Mars/Olympus")
        self.assertEqual(response.status_code, 200)  # форма с ошибкой
        self.user.refresh_from_db()
        self.assertEqual(self.user.notification_timezone, "")

    def test_invalid_email_address_rejected(self):
        response = self._post(notification_address="not-an-email")
        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertEqual(self.user.notification_address, "")

    def test_telegram_is_not_available_yet(self):
        response = self._post(notification_channel="telegram",
                              notification_address="https://evil.example")
        self.assertEqual(response.status_code, 200)
        response = self._post(notification_channel="telegram",
                              notification_address="@student_01")
        self.assertEqual(response.status_code, 200)
        self.assertIn("notification_channel", response.context["form"].errors)

    def test_empty_address_and_timezone_allowed(self):
        response = self._post()
        self.assertEqual(response.status_code, 302)  # fallback на аккаунт/вуз

    @patch("accounts.views.recalculate_student_reminders")
    def test_notification_change_triggers_recalculation(self, recalculate):
        response = self._post(notification_timezone="Europe/Moscow")

        self.assertEqual(response.status_code, 302)
        recalculate.assert_called_once_with(self.user)

    @patch("accounts.views.recalculate_student_reminders")
    def test_name_change_does_not_trigger_recalculation(self, recalculate):
        response = self._post(full_name="Новое имя")

        self.assertEqual(response.status_code, 302)
        recalculate.assert_not_called()

    @patch("accounts.views.recalculate_student_reminders")
    def test_invalid_settings_do_not_trigger_recalculation(self, recalculate):
        response = self._post(notification_timezone="Mars/Olympus")

        self.assertEqual(response.status_code, 200)
        recalculate.assert_not_called()

    @patch("accounts.views.recalculate_student_reminders")
    def test_stale_profile_request_cannot_restore_anonymized_data(self, recalculate):
        from django.test import RequestFactory

        from .views import profile_student

        request = RequestFactory().post("/profile/student/", {
            "full_name": "Имя из старой анкеты",
            "notification_channel": "email",
            "notification_address": "notify@example.com",
            "notification_timezone": "Europe/Moscow",
        })
        request.user = self.user

        anonymize_student(self.user.pk)
        response = profile_student(request)

        self.assertEqual(response.status_code, 302)
        self.user.refresh_from_db()
        self.assertIsNotNone(self.user.anonymized_at)
        self.assertEqual(self.user.full_name, "")
        self.assertEqual(self.user.notification_address, "")
        self.assertEqual(self.user.notification_timezone, "")
        recalculate.assert_not_called()


from exchange.models import (
    ChecklistItem,
    ExchangeParticipation,
    ExchangeRoute,
    PersonalTask,
    Stage,
    University,
)
from reminders.models import Reminder, ReminderStatus
from reminders.planning import recalculate_task

from .services import revoke_consent

from .privacy import anonymize_student


class ConsentRevocationTests(TestCase):
    """отзыв согласия останавливает отправки и журналируется."""

    def setUp(self):
        self.user = User.objects.create_user(
            email="revoke-student@example.com", password="Strong1!pass",
            notifications_enabled=True,
            full_name="Студент Отзыв", role=User.Role.STUDENT,
            is_approved=True, email_verified=True,
            consent_version="1", consented_at=timezone.now())
        self.curator = User.objects.create_user(
            email="revoke-curator@example.com", password="Strong1!pass",
            full_name="Куратор Отзыв", role=User.Role.CURATOR,
            is_approved=True, email_verified=True)

    def _task_with_reminder(self):
        """Активная задача студента с запланированным напоминанием."""
        first = University.objects.create(name="Откуда")
        second = University.objects.create(name="Куда")
        route = ExchangeRoute.objects.create(
            name="Маршрут", from_university=first, to_university=second)
        participation = ExchangeParticipation.objects.create(
            student=self.user, curator=self.curator, route=route)
        item = ChecklistItem.objects.create(
            route=route, stage=Stage.PREPARATION,
            title="Паспорт", display_order=1)
        task = PersonalTask.objects.create(
            participation=participation, item=item,
            assigned_by=self.curator,
            due_at=timezone.now() + timedelta(days=3))
        recalculate_task(task.pk, channel_available=True)
        self.assertTrue(Reminder.objects.filter(
            task=task, status=ReminderStatus.SCHEDULED).exists())
        return task

    def test_revoke_sets_timestamp_and_audit(self):
        self.assertTrue(revoke_consent(self.user, self.user))
        self.user.refresh_from_db()
        self.assertIsNotNone(self.user.consent_revoked_at)
        event = AuditEvent.objects.get(operation="privacy.consent_revoke")
        self.assertEqual(event.object_type, "user")
        self.assertEqual(event.object_id, str(self.user.pk))
        self.assertEqual(event.result, "success")

    def test_revoke_schedules_cleanup(self):
        """Отзыв согласия один раз фиксирует запрос на очистку."""
        stale_user = User.objects.get(pk=self.user.pk)

        self.assertTrue(revoke_consent(self.user, self.user))
        first_revoked_at = self.user.consent_revoked_at

        self.assertFalse(revoke_consent(stale_user, stale_user))

        self.user.refresh_from_db()
        self.assertEqual(self.user.consent_revoked_at, first_revoked_at)

        events = AuditEvent.objects.filter(
            object_type="user",
            object_id=str(self.user.pk),
        )
        event = events.get(operation="privacy.cleanup_scheduled")

        self.assertEqual(event.reason_code, "consent_revoked")
        self.assertEqual(events.filter(operation="privacy.consent_revoke").count(), 1)
        self.assertEqual(events.count(), 2)

    def test_revoke_cancels_scheduled_reminders(self):
        task = self._task_with_reminder()
        with override_settings(REMINDERS_PLANNING_ENABLED=True):
            with self.captureOnCommitCallbacks(execute=True):
                revoke_consent(self.user, self.user)
        self.assertFalse(Reminder.objects.filter(
            task=task, status=ReminderStatus.SCHEDULED).exists())
        self.assertTrue(Reminder.objects.filter(
            task=task, status=ReminderStatus.CANCELLED).exists())

    def test_anonymize_student_preserves_task_history(self):
        task = self._task_with_reminder()
        task.submission_comment = self.user.email
        task.review_comment = self.user.full_name
        task.save(update_fields=["submission_comment", "review_comment"])
        original_status = task.status
        original_due_at = task.due_at

        self.client.force_login(self.user)
        session_key = self.client.session.session_key
        revoke_consent(self.user, self.user)

        self.assertTrue(anonymize_student(self.user.pk))
        self.assertFalse(anonymize_student(self.user.pk))

        self.user.refresh_from_db()
        task.refresh_from_db()

        self.assertIsNotNone(self.user.anonymized_at)
        self.assertFalse(self.user.is_active)
        self.assertFalse(self.user.has_usable_password())
        self.assertEqual(self.user.full_name, "")
        self.assertTrue(self.user.email.endswith("@example.invalid"))
        self.assertFalse(Session.objects.filter(session_key=session_key).exists())

        self.assertEqual(task.participation.student_id, self.user.pk)
        self.assertTrue(task.is_archived)
        self.assertEqual(task.status, original_status)
        self.assertEqual(task.due_at, original_due_at)
        self.assertEqual(task.submission_comment, "")
        self.assertEqual(task.review_comment, "")
        self.assertEqual(Reminder.objects.get(task=task).status, ReminderStatus.CANCELLED)
        self.assertEqual(AuditEvent.objects.filter(
            operation="privacy.cleanup_done",
            object_type="user",
            object_id=str(self.user.pk),
        ).count(), 1)

    def test_cleanup_students_processes_completed_exchange_once(self):
        from exchange.services import complete_exchange

        task = self._task_with_reminder()
        participation = task.participation
        participation.current_stage = Stage.RETURN
        participation.save(update_fields=["current_stage"])
        complete_exchange(self.curator, participation)

        call_command("cleanup_students", stdout=StringIO())
        self.user.refresh_from_db()
        self.assertIsNone(self.user.anonymized_at)

        call_command("cleanup_students", "--apply", stdout=StringIO())
        call_command("cleanup_students", "--apply", stdout=StringIO())

        self.user.refresh_from_db()
        task.refresh_from_db()
        self.assertIsNotNone(self.user.anonymized_at)
        self.assertEqual(task.participation_id, participation.pk)
        self.assertEqual(
            Reminder.objects.get(task=task).status, ReminderStatus.CANCELLED,
        )
        self.assertEqual(AuditEvent.objects.filter(
            operation="privacy.cleanup_done",
            object_id=str(self.user.pk),
        ).count(), 1)

    def test_cleanup_students_replays_without_local_audit(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        revoke_consent(self.user, self.user)
        exported = StringIO()
        call_command("cleanup_students", "--export", stdout=exported)

        # Имитируем старую копию, в которой ещё нет записи об отзыве.
        AuditEvent.objects.filter(
            object_id=str(self.user.pk),
        ).delete()
        User.objects.filter(pk=self.user.pk).update(consent_revoked_at=None)

        with TemporaryDirectory() as directory:
            journal = Path(directory) / "cleanup.json"
            journal.write_text(exported.getvalue(), encoding="utf-8")
            with patch(
                "accounts.management.commands.cleanup_students.connection",
            ) as restore_connection:
                restore_connection.settings_dict = {"NAME": "goglobal_restore"}
                call_command(
                    "cleanup_students", "--replay", str(journal), "--apply",
                    stdout=StringIO(),
                )

        self.user.refresh_from_db()
        self.assertIsNotNone(self.user.anonymized_at)
        self.assertFalse(self.user.has_usable_password())

    def test_revoke_view(self):
        self.client.force_login(self.user)
        response = self.client.get("/profile/consent/revoke/")
        self.assertEqual(response.status_code, 200)
        response = self.client.post("/profile/consent/revoke/")
        self.assertEqual(response.status_code, 302)
        self.user.refresh_from_db()
        self.assertIsNotNone(self.user.consent_revoked_at)

    def test_revoke_view_requires_login(self):
        response = self.client.get("/profile/consent/revoke/")
        self.assertEqual(response.status_code, 302)

class NotificationDeliveryBlockersTests(TestCase):
    """Серверный контракт состояний доставки для UI-02/04."""

    def _user(self, email, role=User.Role.STUDENT, approved=True,
              verified=True, enabled=True):
        return User.objects.create_user(
            email=email, password="Passw0rd!", role=role,
            is_approved=approved, email_verified=verified,
            notifications_enabled=enabled)

    def test_no_blockers_for_verified_approved_user(self):
        from .notification_preferences import notification_delivery_blockers
        account = self._user("ok@ex.com")
        self.assertEqual(notification_delivery_blockers(account), [])

    def test_email_unverified_blocks_delivery(self):
        from .notification_preferences import notification_delivery_blockers
        account = self._user("unverified@ex.com", verified=False)
        self.assertIn("email_unverified",
                      notification_delivery_blockers(account))

    def test_unapproved_buddy_blocks_delivery(self):
        from .notification_preferences import notification_delivery_blockers
        account = self._user("buddy@ex.com", role=User.Role.BUDDY,
                             approved=False)
        self.assertIn("awaiting_approval",
                      notification_delivery_blockers(account))

    def test_unapproved_student_is_not_blocked(self):
        """Студент не проходит ручное одобрение — блокировки нет."""
        from .notification_preferences import notification_delivery_blockers
        account = self._user("student@ex.com", role=User.Role.STUDENT,
                             approved=False)
        self.assertNotIn("awaiting_approval",
                         notification_delivery_blockers(account))

    def test_revoked_privacy_consent_blocks_delivery(self):
        from .notification_preferences import notification_delivery_blockers
        account = self._user("revoked@ex.com")
        account.consent_revoked_at = timezone.now()
        blockers = notification_delivery_blockers(account)
        self.assertIn("privacy_consent_revoked", blockers)
        self.assertLess(blockers.index("privacy_consent_revoked"),
                        len(blockers))

    def test_anonymized_is_top_priority_blocker(self):
        from .notification_preferences import notification_delivery_blockers
        account = self._user("anon@ex.com", verified=False)
        account.anonymized_at = timezone.now()
        account.consent_revoked_at = timezone.now()
        self.assertEqual(
            notification_delivery_blockers(account)[0], "anonymized")

    def test_preferences_page_shows_blockers(self):
        # Отдельная страница настроек остаётся для buddy/куратора.
        account = self._user("page@ex.com", role=User.Role.BUDDY,
                             verified=False)
        self.client.force_login(account)
        response = self.client.get(
            reverse("auth:notification_preferences"))
        self.assertEqual(response.status_code, 200)
        # интерфейс buddy по умолчанию английский
        self.assertContains(response, "will not be delivered yet")

    def test_preferences_page_quiet_for_clear_account(self):
        account = self._user("clear@ex.com", role=User.Role.BUDDY)
        self.client.force_login(account)
        response = self.client.get(
            reverse("auth:notification_preferences"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "не дойдут")
        self.assertNotContains(response, "will not be delivered yet")

    def test_preferences_page_redirects_student_to_profile(self):
        # Студент настраивает уведомления в анкете, не на отдельной странице.
        account = self._user("redir@ex.com")
        self.client.force_login(account)
        response = self.client.get(
            reverse("auth:notification_preferences"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("profile_student"), response["Location"])

    def test_student_profile_shows_blockers(self):
        # Причины недоставки видны студенту в анкете (UI-02/04).
        account = self._user("profile@ex.com")
        account.consent_revoked_at = timezone.now()
        account.save(update_fields=["consent_revoked_at"])
        self.client.force_login(account)
        response = self.client.get(reverse("profile_student"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "не дойдут")

    def test_student_profile_quiet_for_clear_account(self):
        account = self._user("profileclear@ex.com")
        self.client.force_login(account)
        response = self.client.get(reverse("profile_student"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "не дойдут")


class EmailCaseAndApprovalCommandTests(TestCase):
    """D-16.4: единый регистр email и пригодная для Docker команда одобрения."""

    def test_manager_stores_email_lowercase(self):
        """Единая точка нормализации: аккаунт хранится в нижнем регистре."""
        account = User.objects.create_user(
            email="MixedCase@Ex.COM", password="Passw0rd!",
            role=User.Role.STUDENT)
        self.assertEqual(account.email, "mixedcase@ex.com")

    def test_login_accepts_any_email_case(self):
        """Вход регистронезависим: хранимый lowercase, ввод любой."""
        account = User.objects.create_user(
            email="case@ex.com", password="Passw0rd!",
            role=User.Role.STUDENT, is_approved=True,
            email_verified=True)
        response = self.client.post(reverse("auth:login"), {
            "email": "CASE@ex.com",
            "password": "Passw0rd!",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(str(self.client.session.get("_auth_user_id")),
                         str(account.pk))

    def test_duplicate_registration_rejected_in_any_case(self):
        """Повторная регистрация того же адреса в другом регистре запрещена."""
        from .forms import StudentRegistrationForm
        User.objects.create_user(
            email="dup@ex.com", password="Passw0rd!",
            role=User.Role.STUDENT, email_verified=True)
        curator = User.objects.create_user(
            email="cur-dup@ex.com", password="Passw0rd!",
            role=User.Role.CURATOR, is_approved=True)
        invitation = make_invitation(curator)
        form = StudentRegistrationForm(data={
            "invitation_code": invitation.code,
            "email": "DUP@ex.com",
            "password": "Passw0rd!",
            "consent_personal_data": "on",
        })
        self.assertFalse(form.is_valid())
        self.assertIn("email", form.errors)

    @override_settings(
        APPROVE_USER_COMMAND_PREFIX=(
            "docker compose -f docker-compose.prod.yml"
            " exec web python manage.py"),
        TEAM_NOTIFICATIONS_EMAIL="team@ex.com",
    )
    def test_approval_email_contains_docker_command(self):
        """На проде письмо содержит копируемую docker-команду."""
        from .emails import send_approval_request
        buddy = User.objects.create_user(
            email="newbuddy@ex.com", password="Passw0rd!",
            role=User.Role.BUDDY, is_approved=False,
            email_verified=True, full_name="Тест Buddy")
        result = send_approval_request(buddy)
        self.assertIs(result, MailResult.ACCEPTED)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["team@ex.com"])
        self.assertIn(
            "docker compose -f docker-compose.prod.yml"
            " exec web python manage.py"
            " approve_user newbuddy@ex.com --by",
            mail.outbox[0].body,
        )

    @override_settings(TEAM_NOTIFICATIONS_EMAIL="team@ex.com")
    def test_approval_email_default_command_is_manage_py(self):
        """Локально без настройки остаётся python manage.py."""
        from .emails import send_approval_request
        buddy = User.objects.create_user(
            email="newbuddy@ex.com", password="Passw0rd!",
            role=User.Role.BUDDY, is_approved=False,
            email_verified=True, full_name="Тест Buddy")
        send_approval_request(buddy)
        self.assertIn(
            "python manage.py approve_user newbuddy@ex.com --by",
            mail.outbox[0].body,
        )
