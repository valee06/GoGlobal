"""Explicit opt-in to service notifications; authentication emails are separate."""
from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import get_language

from .audit import record_domain_event
from .models import User


CONSENT_RU = "Я согласен получать уведомления GoGlobal о задачах, сроках и изменениях обмена по электронной почте на указанный адрес."
CONSENT_EN = "I agree to receive GoGlobal notifications about tasks, deadlines and exchange updates at the specified email address."


def consent_field():
    english = (get_language() or "ru").startswith("en")
    return forms.BooleanField(required=False, label=CONSENT_EN if english else CONSENT_RU,
        help_text="Optional. You can withdraw consent here and save your changes." if english else "Необязательно. Чтобы отозвать согласие, снимите галочку и сохраните изменения.")


class NotificationPreferencesForm(forms.Form):
    notification_channel = forms.ChoiceField(choices=[("email", "Email")])
    notification_address = forms.EmailField(required=False, max_length=150)
    notifications_enabled = forms.BooleanField(required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        english = (get_language() or "ru").startswith("en")
        self.fields["notification_channel"].label = "Notification channel" if english else "Канал уведомлений"
        self.fields["notification_address"].label = "Delivery email" if english else "Адрес доставки"
        self.fields["notification_address"].help_text = "Leave empty to use your account email." if english else "Оставьте пустым, чтобы использовать почту аккаунта."
        self.fields["notifications_enabled"] = consent_field()


def save_notification_preferences(user, data):
    from .services import recalculate_student_reminders
    with transaction.atomic():
        current = User.objects.select_for_update().get(pk=user.pk)
        if not current.is_active or current.anonymized_at or current.consent_revoked_at:
            return False
        enabled = bool(data["notifications_enabled"])
        changed = any(getattr(current, name) != data[name] for name in
            ("notification_channel", "notification_address", "notifications_enabled"))
        if not changed:
            return True
        now = timezone.now()
        if enabled:
            current.notifications_consented_at = now
            current.notifications_revoked_at = None
        elif current.notifications_enabled:
            current.notifications_revoked_at = now
        current.notification_channel = data["notification_channel"]
        current.notification_address = data["notification_address"]
        current.notifications_enabled = enabled
        current.save(update_fields=["notification_channel", "notification_address", "notifications_enabled",
            "notifications_consented_at", "notifications_revoked_at"])
        record_domain_event(operation="notifications.preferences", object_type="user", result="success",
            actor_id=user.pk, object_id=str(user.pk), reason_code="enabled" if enabled else "disabled")
        transaction.on_commit(lambda: recalculate_student_reminders(current))
    return True


def notification_delivery_blockers(user):
    """Причины, по которым письма не дойдут даже при включённых
    уведомлениях — серверный контракт состояний для UI-02/04.

    Возвращает машиночитаемые коды в порядке приоритета показа.
    Состояние «галочка снята» сюда не входит: это штатный выбор
    пользователя, а не блокировка доставки. Пустой список у
    пользователя с включёнными уведомлениями означает, что письма
    должны доходить. Запреты здесь только констатируются — ни один
    код не снимается и согласие не восстанавливается автоматически.
    """
    blockers = []
    if user.anonymized_at is not None:
        blockers.append("anonymized")
    if user.consent_revoked_at is not None:
        blockers.append("privacy_consent_revoked")
    if not user.is_active:
        blockers.append("account_inactive")
    if not user.email_verified:
        blockers.append("email_unverified")
    if user.role != User.Role.STUDENT and not user.is_approved:
        blockers.append("awaiting_approval")
    if user.notification_channel != User.NotificationChannel.EMAIL:
        blockers.append("channel_unavailable")
    return blockers


@login_required
def notification_preferences(request):
    user = request.user
    english = (get_language() or "ru").startswith("en")
    if user.role == User.Role.STUDENT:
        settings_url = reverse("profile_student") + "?" + urlencode({"lang": "en" if english else "ru"})
        if request.method == "GET":
            return redirect(settings_url)

    form = NotificationPreferencesForm(request.POST if request.method == "POST" else None,
        initial={"notification_channel": user.notification_channel,
                 "notification_address": user.notification_address,
                 "notifications_enabled": user.notifications_enabled})
    if request.method == "POST" and form.is_valid():
        if save_notification_preferences(user, form.cleaned_data):
            messages.success(request, "Notification preferences saved." if english else "Настройки уведомлений сохранены.")
            if user.role == User.Role.STUDENT:
                return redirect(settings_url)
            return redirect(request.get_full_path())
        form.add_error(None, "Notifications unavailable for this account." if english else "Для этого аккаунта уведомления недоступны.")
    return render(request, "auth/notification_preferences.html",
                  {"form": form,
                   "delivery_blockers": notification_delivery_blockers(user)})
