from django.utils.translation import gettext_lazy as ui_lazy
from django import forms
from django.contrib.auth.password_validation import password_validators_help_texts, validate_password
from django.utils.functional import lazy
from django.utils import timezone
from django.conf import settings
import re
from django.core.validators import EmailValidator

from .email_utils import normalize_email_address
from .models import Invitation, OneTimeCode, User


password_help_text = lazy(lambda: " ".join(password_validators_help_texts()), str)()


class StaffRegistrationForm(forms.Form):
    full_name = forms.CharField(
        max_length=150,
        label=ui_lazy('Имя и фамилия'),
    )
    email = forms.EmailField(
        label=ui_lazy('Электронная почта'),
    )
    password = forms.CharField(
        widget=forms.PasswordInput,
        label=ui_lazy('Пароль'),
        help_text=password_help_text,
    )
    role = forms.ChoiceField(
        choices=[
            (User.Role.CURATOR, ui_lazy('Куратор')),
            (User.Role.BUDDY, "Buddy"),
        ],
        widget=forms.RadioSelect,
        label=ui_lazy('Роль'),
    )
    consent_personal_data = forms.BooleanField(
        label=ui_lazy('Согласие на обработку персональных данных'),
    )

    def __init__(self, *args, selected_role=None, **kwargs):
        super().__init__(*args, **kwargs)

        self.selected_role = selected_role

        if selected_role in (User.Role.CURATOR, User.Role.BUDDY):
            self.fields["role"].widget = forms.HiddenInput()
            self.fields["role"].initial = selected_role

    def clean_email(self):
        email = normalize_email_address(self.cleaned_data["email"])
        existing = User.objects.filter(email__iexact=email).first()
        if existing:
            if existing.email_verified:
                raise forms.ValidationError(
                    ui_lazy('Пользователь с таким email уже зарегистрирован')
                )
            # Почта не подтверждена — старый аккаунт заменим
            self._replaces_user = existing
        return email

    def clean_password(self):
        password = self.cleaned_data["password"]
        validate_password(password)
        return password

    def clean_role(self):
        role = self.cleaned_data["role"]

        if role not in (User.Role.CURATOR, User.Role.BUDDY):
            raise forms.ValidationError(ui_lazy('Недопустимая роль'))

        if self.selected_role and role != self.selected_role:
            raise forms.ValidationError(
                ui_lazy('Роль не соответствует выбранной форме регистрации')
            )

        return role

    def save(self):
        data = self.cleaned_data

        return User.objects.create_user(
            email=data["email"],
            password=data["password"],
            full_name=data["full_name"],
            role=data["role"],
            is_approved=False,
            email_verified=False,
            consent_version=settings.CONSENT_VERSION,
            consented_at=timezone.now(),
        )


class StudentRegistrationForm(forms.Form):
    """регистрация студента по коду куратора."""
    invitation_code = forms.CharField(max_length=12, label=ui_lazy('Код куратора'))
    email = forms.EmailField(label=ui_lazy('Электронная почта'))
    password = forms.CharField(
        widget=forms.PasswordInput,
        label=ui_lazy('Пароль'),
        help_text=password_help_text,
    )
    consent_personal_data = forms.BooleanField(
        label=ui_lazy('Согласие на обработку персональных данных'))

    def clean_invitation_code(self):
        code = self.cleaned_data["invitation_code"].strip().upper()
        try:
            invitation = Invitation.objects.get(code=code)
        except Invitation.DoesNotExist:
            raise forms.ValidationError(
                ui_lazy('Код недействителен или больше не действует. Уточните код у куратора'))
        if not invitation.is_valid():
            raise forms.ValidationError(
                ui_lazy('Код недействителен или больше не действует. Уточните код у куратора'))
        self.invitation = invitation
        return code

    def clean_email(self):
        email = normalize_email_address(self.cleaned_data["email"])
        existing = User.objects.filter(email__iexact=email).first()
        if existing:
            if existing.email_verified:
                raise forms.ValidationError(
                    ui_lazy('Пользователь с таким email уже зарегистрирован')
                )
            # Почта не подтверждена — старый аккаунт заменим
            self._replaces_user = existing
        return email

    def clean_password(self):
        password = self.cleaned_data["password"]
        validate_password(password)
        return password


class EmailCodeForm(forms.Form):
    """ввод 6-значного кода."""
    code = forms.CharField(max_length=6, min_length=6, label=ui_lazy('Код из письма'))

    def clean_code(self):
        code = self.cleaned_data["code"].strip()
        if not code.isdigit():
            raise forms.ValidationError(ui_lazy('Код — 6 цифр из письма'))
        return code


class LoginForm(forms.Form):
    """вход."""
    email = forms.EmailField(label=ui_lazy('Электронная почта'))
    password = forms.CharField(widget=forms.PasswordInput, label=ui_lazy('Пароль'))

    def clean_email(self):
        # аккаунты хранятся в нижнем регистре — вход нечувствителен к регистру
        return normalize_email_address(self.cleaned_data["email"])


class ResetRequestForm(forms.Form):
    """запрос восстановления."""
    email = forms.EmailField(label=ui_lazy('Электронная почта'))

    def clean_email(self):
        return normalize_email_address(self.cleaned_data["email"])


class ResetConfirmForm(forms.Form):
    new_password = forms.CharField(
        widget=forms.PasswordInput,
        label=ui_lazy('Новый пароль'),
        help_text=password_help_text,
    )
    new_password_confirm = forms.CharField(
        widget=forms.PasswordInput,
        label=ui_lazy('Повторите новый пароль'),
    )

    def clean(self):
        cleaned = super().clean()

        password = cleaned.get("new_password")
        confirmation = cleaned.get("new_password_confirm")

        if password and confirmation and password != confirmation:
            self.add_error(
                "new_password_confirm",
                ui_lazy('Пароли не совпадают'),
            )

        if password:
            try:
                validate_password(password)
            except forms.ValidationError as exc:
                self.add_error("new_password", exc)

        return cleaned


from .notification_preferences import consent_field


class StudentProfileForm(forms.Form):
    """Анкета студента: имя и настройки доставки уведомлений."""

    full_name = forms.CharField(
        max_length=150, label=ui_lazy('Имя и фамилия'))
    notification_channel = forms.ChoiceField(
        choices=User.NotificationChannel.choices,
        label=ui_lazy('Канал уведомлений'))
    notification_address = forms.CharField(
        max_length=150, required=False,
        label=ui_lazy('Адрес доставки'),
        help_text=ui_lazy('Для email — адрес почты, для Telegram — @username. '
                          'Пусто — почта аккаунта.'))
    notification_timezone = forms.CharField(
        max_length=64, required=False,
        label=ui_lazy('Часовой пояс для уведомлений'),
        help_text=ui_lazy('Например Europe/Moscow. Пусто — пояс вуза по этапу задачи.'))

    notifications_enabled = forms.BooleanField(required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["notification_channel"].choices = [("email", "Email")]
        from django.utils.translation import get_language
        self.fields["notification_address"].help_text = (
            "Leave empty to use your account email."
            if (get_language() or "ru").startswith("en") else "Пусто — почта аккаунта."
        )
        self.fields["notifications_enabled"] = consent_field()

    def clean_notification_timezone(self):
        from zoneinfo import ZoneInfoNotFoundError
        from exchange.timezones import resolve_zoneinfo
        value = self.cleaned_data["notification_timezone"].strip()
        if value:
            try:
                resolve_zoneinfo(value)
            except (ZoneInfoNotFoundError, ValueError):
                raise forms.ValidationError(
                    ui_lazy('Неизвестный часовой пояс.'))
        return value.lower()

    def clean_notification_address(self):
        value = self.cleaned_data["notification_address"].strip()
        channel = self.cleaned_data.get("notification_channel")
        if not value:
            return value
        if channel == User.NotificationChannel.EMAIL:
            EmailValidator()(value)  # стандартное сообщение Django
        elif channel == User.NotificationChannel.TELEGRAM:
            if not re.fullmatch(r"@?[A-Za-z0-9_]{5,32}", value):
                raise forms.ValidationError(
                    ui_lazy('Укажите Telegram в виде @username.'))
        return value


class BuddyProfileForm(forms.Form):
    """Профиль buddy: контакты, язык, график и границы роли."""

    full_name = forms.CharField(
        label=ui_lazy('Имя и фамилия'),
        max_length=150,
    )

    contact_type = forms.CharField(
        label=ui_lazy('Способ связи'),
        max_length=50,
        required=False,
        help_text=ui_lazy('Например: Telegram, телефон, почта.'),
    )

    contact_value = forms.CharField(
        label=ui_lazy('Контакт'),
        max_length=150,
        required=False,
        help_text=ui_lazy('Адрес или номер, который увидит студент.'),
    )

    language = forms.CharField(
        label=ui_lazy('Язык общения'),
        max_length=50,
        required=False,
    )

    responsible_time = forms.CharField(
        label=ui_lazy('Время ответа / график'),
        max_length=150,
        required=False,
        help_text=ui_lazy('Укажите часы доступности и часовой пояс.'),
    )

    role_boundaries = forms.CharField(
        label=ui_lazy('Границы роли'),
        widget=forms.Textarea(attrs={"rows": 3}),
        required=False,
        help_text=ui_lazy('С чем buddy помогает, а что решает куратор.'),
    )

    def __init__(self, *args, **kwargs):
        from django.utils.translation import get_language

        super().__init__(*args, **kwargs)

        if not (get_language() or "ru").startswith("en"):
            return

        labels = {
            "full_name": "Full name",
            "contact_type": "Contact method",
            "contact_value": "Contact details",
            "language": "Communication language",
            "responsible_time": "Availability / response hours",
            "role_boundaries": "Scope of assistance",
        }

        help_texts = {
            "contact_type": "For example: Telegram, phone or email.",
            "contact_value": "The address or number students will see.",
            "responsible_time": (
                "Include your time zone, for example: "
                "Mon–Fri, 10:00–18:00, Europe/Moscow."
            ),
            "role_boundaries": (
                "Explain what you can help with "
                "and what should be handled by the curator."
            ),
        }

        for name, label in labels.items():
            self.fields[name].label = label

        for name, help_text in help_texts.items():
            self.fields[name].help_text = help_text

        self.fields["full_name"].error_messages["required"] = (
            "Enter your full name."
        )