from django import forms
from django.utils import timezone

from .models import (ChecklistItem, ExchangeParticipation, ExchangeRoute,
                     ProblemCategory, ResponsibleContact, Stage, University)

from accounts.models import BuddyProfile, User


class UniversityForm(forms.ModelForm):
    class Meta:
        model = University
        fields = ["name", "city", "country", "timezone"]

        labels = {
            "name": "Название вуза",
            "city": "Город",
            "country": "Страна",
            "timezone": "Часовой пояс",
        }

        help_texts = {
            "timezone": (
                "Укажите часовой пояс в формате Europe/Moscow "
                "или Asia/Shanghai."
            ),
        }

        widgets = {
            "name": forms.TextInput(attrs={
                "placeholder": "Например, Учебный университет А",
            }),
            "city": forms.TextInput(attrs={
                "placeholder": "Например, Москва",
            }),
            "country": forms.TextInput(attrs={
                "placeholder": "Например, Россия",
            }),
            "timezone": forms.TextInput(attrs={
                "placeholder": "Europe/Moscow",
            }),
        }

        error_messages = {
            "name": {
                "required": "Введите название вуза.",
                "unique": "Вуз с таким названием уже существует.",
            },
            "timezone": {
                "required": "Укажите часовой пояс.",
            },
        }

    def clean_timezone(self):
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        value = self.cleaned_data["timezone"].strip()

        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise forms.ValidationError(
                "Неизвестный часовой пояс. "
                "Например: Europe/Moscow или Asia/Shanghai."
            )

        return value


class RouteForm(forms.ModelForm):
    class Meta:
        model = ExchangeRoute
        fields = ["name", "from_university", "to_university"]

        labels = {
            "name": "Название маршрута",
            "from_university": "Отправляющий вуз",
            "to_university": "Принимающий вуз",
        }

        help_texts = {
            "from_university": "Вуз, из которого отправляется студент.",
            "to_university": "Вуз, в котором студент будет учиться по обмену.",
        }

        widgets = {
            "name": forms.TextInput(attrs={
                "placeholder": "Например, Москва — Касабланка",
            }),
        }

        error_messages = {
            "name": {
                "required": "Введите название маршрута.",
            },
            "from_university": {
                "required": "Выберите отправляющий вуз.",
                "invalid_choice": "Этот вуз недоступен. Выберите другой.",
            },
            "to_university": {
                "required": "Выберите принимающий вуз.",
                "invalid_choice": "Этот вуз недоступен. Выберите другой.",
            },
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        universities = University.objects.filter(
            is_archived=False,
        ).order_by("name", "pk")

        for field_name in ("from_university", "to_university"):
            self.fields[field_name].queryset = universities
            self.fields[field_name].empty_label = "Выберите вуз"

    def clean(self):
        cleaned = super().clean()

        from_university = cleaned.get("from_university")
        to_university = cleaned.get("to_university")

        if (
            from_university is not None
            and to_university is not None
            and from_university == to_university
        ):
            self.add_error(
                "to_university",
                "Отправляющий и принимающий вузы должны различаться.",
            )

        return cleaned


class ChecklistItemForm(forms.ModelForm):
    """Пункт чек-листа. В buddy_mode поле этапа скрыто — buddy
    создаёт и редактирует только пункты этапа stay (этап неизменен)."""
    class Meta:
        model = ChecklistItem
        fields = ["title", "stage", "display_order"]

        labels = {
            "title": "Название пункта",
            "stage": "Этап обмена",
            "display_order": "Порядковый номер",
        }

        help_texts = {
            "title": "Например, проверить срок действия паспорта.",
            "stage": "Выберите этап, к которому относится пункт.",
            "display_order": (
                "Число от 0. Меньший номер отображается раньше. "
                "Внутри одного этапа номера не должны повторяться."
            ),
        }

        widgets = {
            "title": forms.TextInput(attrs={
                "placeholder": "Что необходимо сделать студенту?",
            }),
            "display_order": forms.NumberInput(attrs={
                "min": 0,
                "step": 1,
            }),
        }

        error_messages = {
            "title": {
                "required": "Введите название пункта.",
            },
            "stage": {
                "required": "Выберите этап обмена.",
                "invalid_choice": "Выберите этап из списка.",
            },
            "display_order": {
                "required": "Укажите порядковый номер.",
                "invalid": "Введите целое число.",
                "min_value": "Номер не может быть отрицательным.",
            },
        }

    def clean(self):
        cleaned = super().clean()

        stage = cleaned.get("stage")
        display_order = cleaned.get("display_order")
        route_id = self.instance.route_id

        if (
            route_id is not None
            and stage is not None
            and display_order is not None
        ):
            duplicates = ChecklistItem.objects.filter(
                route_id=route_id,
                stage=stage,
                display_order=display_order,
            )

            if self.instance.pk:
                duplicates = duplicates.exclude(pk=self.instance.pk)

            if duplicates.exists():
                self.add_error(
                    "display_order",
                    "Этот номер уже занят на выбранном этапе. "
                    "Укажите другой.",
                )

        return cleaned
    
    def __init__(self, *args, buddy_mode=False, **kwargs):
        super().__init__(*args, **kwargs)
        if buddy_mode:
            # этап buddy не выбирает и не меняет — всегда stay
            del self.fields["stage"]

    def save(self, commit=True):
        item = super().save(commit=False)
        if "stage" not in self.fields:
            item.stage = Stage.STAY
        if commit:
            item.save()
        return item


class ParticipationForm(forms.ModelForm):
    """Маршрут и этап участия; студент и куратор задаются сервером."""

    class Meta:
        model = ExchangeParticipation
        fields = ["route", "current_stage"]

        labels = {
            "route": "Маршрут обмена",
            "current_stage": "Этап обмена",
        }

        help_texts = {
            "route": (
                "Выберите маршрут между отправляющим "
                "и принимающим вузами."
            ),
            "current_stage": (
                "Подготовка — до поездки; пребывание — во время "
                "обмена; возвращение — после поездки."
            ),
        }

        error_messages = {
            "route": {
                "required": "Выберите маршрут обмена.",
                "invalid_choice": (
                    "Этот маршрут недоступен. Выберите другой."
                ),
            },
            "current_stage": {
                "required": "Выберите этап обмена.",
                "invalid_choice": "Выберите этап из списка.",
            },
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        self.fields["route"].queryset = (
            ExchangeRoute.objects
            .filter(
                is_archived=False,
                from_university__is_archived=False,
                to_university__is_archived=False,
            )
            .order_by("name", "pk")
        )

        self.fields["route"].empty_label = "Выберите маршрут"
        if self.instance.pk:
            self.fields["current_stage"].disabled = True
            self.fields["current_stage"].help_text = (
                "Для перехода используйте кнопку "
                "«На следующий этап» в карточке студента."
            )


class AssignBuddyForm(forms.Form):
    """для выбора доступны только активные подтверждённые buddy;
    в подписи показываем язык и время ответа из профиля."""
    buddy = forms.ModelChoiceField(
        queryset=User.objects.filter(
            role=User.Role.BUDDY, is_approved=True, is_active=True),
        label="Buddy",
        empty_label="— выберите buddy —",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["buddy"].label_from_instance = self._buddy_label

    @staticmethod
    def _buddy_label(buddy):
        parts = [buddy.full_name.strip() or buddy.email]
        try:
            profile = buddy.buddy_profile
        except BuddyProfile.DoesNotExist:
            profile = None
        if profile is not None:
            if profile.language:
                parts.append(profile.language)
            if profile.responsible_time:
                parts.append(profile.responsible_time)
        return " — ".join(parts)


# Персональные задачи 

class AwareDateTimeField(forms.DateTimeField):
    """datetime-local отдаёт naive-время.

    Трактуем его в поясе display_tz (пояс вуза по этапу задачи);
    без него — в серверном поясе.
    """
    def __init__(self, *args, display_tz=None, **kwargs):
        self.display_tz = display_tz
        super().__init__(*args, **kwargs)

    def clean(self, value):
        value = super().clean(value)
        if value is not None and timezone.is_naive(value):
            value = timezone.make_aware(
                value, self.display_tz or timezone.get_current_timezone())
        return value


class TaskAssignForm(forms.Form):
    items = forms.ModelMultipleChoiceField(
        queryset=ChecklistItem.objects.none(),
        label="Пункты чек-листа",
        widget=forms.CheckboxSelectMultiple,
    )

    due_at = AwareDateTimeField(
        required=False,
        label="Срок — необязательно",
        widget=forms.DateTimeInput(
            attrs={"type": "datetime-local"},
            format="%Y-%m-%dT%H:%M",
        ),
        help_text="Без срока напоминания по задаче не планируются.",
    )

    def __init__(self, *args, items=None, due_tz=None, **kwargs):
        from django.utils.translation import get_language

        super().__init__(*args, **kwargs)

        if items is not None:
            self.fields["items"].queryset = items
        if due_tz is not None:
            self.fields["due_at"].display_tz = due_tz
            self.fields["due_at"].help_text += f" Время в поясе {due_tz.key}."

        english = (get_language() or "ru").startswith("en")

        self.fields["items"].error_messages.update({
            "required": (
                "Select at least one checklist item."
                if english
                else "Выберите хотя бы один пункт чек-листа."
            ),
            "invalid_choice": (
                "One of the selected items is unavailable. Reload the page."
                if english
                else "Один из выбранных пунктов недоступен. Обновите страницу."
            ),
        })

        if english:
            self.fields["items"].label = "Checklist items"
            self.fields["due_at"].label = "Deadline — optional"
            self.fields["due_at"].help_text = (
                "No task reminders are scheduled without a deadline."
            )
            self.fields["due_at"].error_messages["invalid"] = (
                "Enter a valid date and time."
            )


class TaskDeadlineForm(forms.Form):
    """изменение срока персональной задачи."""
    due_at = AwareDateTimeField(
        required=False, label="Новый срок",
        widget=forms.DateTimeInput(
            attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"),
        help_text="Оставьте пустым, чтобы убрать срок (напоминания отменятся).",
    )

    def __init__(self, *args, due_tz=None, **kwargs):
        super().__init__(*args, **kwargs)
        if due_tz is not None:
            self.fields["due_at"].display_tz = due_tz
            self.fields["due_at"].help_text += f" Время в поясе {due_tz.key}."


class TaskSubmitForm(forms.Form):
    """отметка выполнения / повторная подача задачи."""
    comment = forms.CharField(
        required=False, label="Комментарий (необязательно)",
        widget=forms.Textarea(attrs={"rows": 3}))


class TaskReviewForm(forms.Form):
    DECISIONS = (
        ("confirm", "Подтвердить"),
        ("revise", "Вернуть на доработку"),
    )

    decision = forms.ChoiceField(
        choices=DECISIONS,
        label="Решение",
        widget=forms.RadioSelect,
    )

    comment = forms.CharField(
        required=False,
        label="Комментарий",
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text="При возврате на доработку укажите причину.",
    )

    def __init__(self, *args, **kwargs):
        from django.utils.translation import get_language

        super().__init__(*args, **kwargs)

        english = (get_language() or "ru").startswith("en")

        self.revision_required_message = (
            "Explain what the student needs to revise."
            if english
            else "Укажите причину возврата на доработку."
        )

        if english:
            self.fields["decision"].label = "Decision"
            self.fields["decision"].choices = (
                ("confirm", "Confirm"),
                ("revise", "Return for revision"),
            )
            self.fields["decision"].error_messages.update({
                "required": "Select a decision.",
                "invalid_choice": "Select one of the available decisions.",
            })

            self.fields["comment"].label = "Comment"
            self.fields["comment"].help_text = (
                "A reason is required when returning a task for revision."
            )

    def clean(self):
        cleaned = super().clean()

        if (
            cleaned.get("decision") == "revise"
            and not (cleaned.get("comment") or "").strip()
        ):
            self.add_error(
                "comment",
                self.revision_required_message,
            )

        return cleaned
    


class InstructionForm(forms.Form):
    """Создание/редактирование инструкции маршрута.

    Неполный материал допустим — он сохранится черновиком; проверки
    полноты выполняет публикация (сервис publish_instruction).
    """
    title = forms.CharField(max_length=255, label="Название")
    body = forms.CharField(widget=forms.Textarea, required=False,
                           label="Текст инструкции")
    source = forms.CharField(max_length=500, required=False,
                             label="Источник (ссылка или название)")
    verified_at = forms.DateTimeField(
        required=False, label="Дата проверки актуальности",
        widget=forms.DateTimeInput(attrs={"type": "datetime-local"}),
        input_formats=["%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S",
                       "%Y-%m-%d %H:%M"])


class ProblemCategoryForm(forms.Form):
    name = forms.CharField(max_length=255, label="Название категории")
    description = forms.CharField(widget=forms.Textarea, required=False,
                                  label="Описание")
    display_order = forms.IntegerField(min_value=0, initial=0,
                                       label="Порядок отображения")
    is_active = forms.BooleanField(required=False, initial=True,
                                   label="Активна")


class ResponsibleContactForm(forms.Form):
    name = forms.CharField(max_length=255, label="Имя или служба")
    responsibility = forms.CharField(
        max_length=500, required=False, label="Зона ответственности")
    contact_type = forms.CharField(
        max_length=50, label="Тип связи",
        help_text="email, telegram, phone или ссылка (url)")
    contact_value = forms.CharField(max_length=255, label="Значение связи")
    work_schedule = forms.CharField(
        widget=forms.Textarea, required=False, label="График работы",
        help_text="Свободный текст с часами и часовым поясом")
    is_active = forms.BooleanField(required=False, initial=True,
                                   label="Активен")


class HelpRoutingForm(forms.Form):
    category = forms.ModelChoiceField(
        queryset=ProblemCategory.objects.none(), label="Категория")
    contact = forms.ModelChoiceField(
        queryset=ResponsibleContact.objects.none(), required=False,
        label="Контакт (необязательно)")
    first_steps = forms.CharField(widget=forms.Textarea, required=False,
                                  label="Первые действия")
    priority = forms.IntegerField(min_value=0, initial=0, label="Приоритет")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["category"].queryset = (
            ProblemCategory.objects.filter(is_active=True)
            .order_by("display_order", "name"))
        self.fields["contact"].queryset = (
            ResponsibleContact.objects.filter(is_active=True)
            .order_by("name"))