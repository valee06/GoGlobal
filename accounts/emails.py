from enum import Enum
from smtplib import SMTPRecipientsRefused, SMTPResponseException

from django.conf import settings
from django.core.mail import send_mail
from django.utils.translation import get_language
from django.utils import timezone


class MailResult(Enum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    UNKNOWN = "unknown"


class MailSendError(Exception):
    """Ошибка отправки письма."""

    def __init__(self, result: MailResult):
        self.result = result
        super().__init__(f"Email send result: {result.value}")


def send_email(to: str, subject: str, message: str) -> MailResult:
    """Общая отправка письма через настроенный Django mail backend."""
    try:
        sent_count = send_mail(
            subject=subject,
            message=message,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[to],
            fail_silently=False,
        )
    except (SMTPRecipientsRefused, SMTPResponseException):
        return MailResult.REJECTED
    except Exception:
        # В том числе таймаут: неизвестно, успел ли сервер принять письмо.
        return MailResult.UNKNOWN

    return MailResult.ACCEPTED if sent_count == 1 else MailResult.REJECTED


def _code_email_texts(purpose: str, code: str) -> tuple[str, str]:
    """Тема и текст письма с кодом на языке текущего запроса (RU/EN)."""
    english = (get_language() or "ru").startswith("en")

    if purpose == "email_verify":
        ttl_minutes = settings.EMAIL_CODE_TTL_MINUTES

        if english:
            subject = "Verify your email — GoGlobal"
            message = (
                f"Your email verification code: {code}\n"
                f"The code is valid for {ttl_minutes} minutes.\n"
                "If you did not request this code, ignore this email."
            )
        else:
            subject = "Подтверждение почты — GoGlobal"
            message = (
                f"Ваш код подтверждения почты: {code}\n"
                f"Срок действия кода — {ttl_minutes} минут.\n"
                "Если вы не запрашивали код, проигнорируйте письмо."
            )

    elif purpose == "password_reset":
        ttl_minutes = settings.RESET_CODE_TTL_MINUTES

        if english:
            subject = "Password recovery — GoGlobal"
            message = (
                f"Your password recovery code: {code}\n"
                f"The code is valid for {ttl_minutes} minutes.\n"
                "If you did not request this code, ignore this email."
            )
        else:
            subject = "Восстановление пароля — GoGlobal"
            message = (
                f"Ваш код восстановления пароля: {code}\n"
                f"Срок действия кода — {ttl_minutes} минут.\n"
                "Если вы не запрашивали код, проигнорируйте письмо."
            )

    else:
        raise ValueError(f"Unknown email purpose: {purpose}")

    return subject, message


def send_code_email(to: str, code: str, purpose: str) -> MailResult:
    subject, message = _code_email_texts(purpose, code)
    return send_email(to, subject, message)


def send_code_email_or_raise(to: str, code: str, purpose: str) -> None:
    result = send_code_email(to, code, purpose)

    if result is not MailResult.ACCEPTED:
        raise MailSendError(result)

def send_approval_request(user) -> MailResult:
    """Уведомление команде: куратор/buddy подтвердил почту и ждёт одобрения.

    Сбой отправки не должен ломать подтверждение почты."""
    role_label = user.get_role_display()
    subject = f"GoGlobal: новый {role_label} ждёт одобрения"
    message = (
        f"В GoGlobal зарегистрировался и подтвердил почту новый {role_label}.\n\n"
        f"Имя: {user.full_name or '—'}\n"
        f"Email: {user.email}\n\n"
        "Чтобы открыть доступ, выполните на сервере в каталоге проекта:\n"
        f"{settings.APPROVE_USER_COMMAND_PREFIX}"
        f" approve_user {user.email} --by \"<ваше имя>\" --approve\n\n"
        "Если заявка не наша — ничего не делайте: без одобрения доступ не откроется."
    )
    return send_email(settings.TEAM_NOTIFICATIONS_EMAIL, subject, message)


def send_deadline_changed(task, display_tz=None) -> MailResult:
    """уведомление студенту о переносе срока задачи.

    Содержит уже сохранённый новый срок и ссылку на карточку задачи;
    доступ по ссылке всё равно проверяется сервером после входа.
    Срок показывается в поясе display_tz (пояс вуза по этапу задачи)
    с явной подписью пояса, чтобы время не читалось двусмысленно.
    """
    student = task.participation.student
    if not student.can_receive_notifications:
        return MailResult.REJECTED
    if task.due_at:
        local_due = (timezone.localtime(task.due_at, display_tz)
                     if display_tz is not None
                     else timezone.localtime(task.due_at))
        due = local_due.strftime("%d.%m.%Y %H:%M")
        if display_tz is not None:
            due += f" ({display_tz.key})"
    else:
        due = None
    url = f"{settings.SITE_URL}/exchange/tasks/{task.pk}/"
    if get_language() == "en":
        subject = f"GoGlobal: deadline changed for task #{task.pk}"
        message = (
            f"The deadline for \"{task.item.title}\" has been changed.\n\n"
            f"New deadline: {due or 'not set'}\n\n"
            f"Open the task: {url}\n"
        )
    else:
        subject = f"GoGlobal: перенесён срок задачи «{task.item.title}»"
        message = (
            f"Срок задачи «{task.item.title}» изменён.\n\n"
            f"Новый срок: {due or 'не установлен'}\n\n"
            f"Открыть задачу: {url}\n"
        )
    return send_email(student.notification_address.strip() or student.email.strip(), subject, message)