from django import forms
from django.utils import timezone

from .models import (ChecklistItem, ExchangeParticipation, ExchangeRoute,
                     ProblemCategory, ResponsibleContact, Stage, University)

from accounts.models import BuddyProfile, User


from django.utils.translation import gettext_lazy as _


class UniversityForm(forms.ModelForm):
    class Meta:
        model = University
        fields = ["name", "city", "country", "timezone"]

        labels = {
            "name": _("Название вуза"),
            "city": _("Город"),
            "country": _("Страна"),
            "timezone": _("Часовой пояс"),
        }

        help_texts = {
            "timezone": _(
                "Укажите часовой пояс в формате Europe/Moscow "
                "или Asia/Shanghai."
            ),
        }

        widgets = {
            "name": forms.TextInput(attrs={
                "placeholder": _("Например, Учебный университет А"),
            }),
            "city": forms.TextInput(attrs={
                "placeholder": _("Например, Москва"),
            }),
            "country": forms.TextInput(attrs={
                "placeholder": _("Например, Россия"),
            }),
            "timezone": forms.TextInput(attrs={
                "placeholder": "Europe/Moscow",
            }),
        }

        error_messages = {
            "name": {
                "required": _("Введите название вуза."),
                "unique": _("Вуз с таким названием уже существует."),
            },
            "timezone": {
                "required": _("Укажите часовой пояс."),
            },
        }

    def clean_timezone(self):
        from zoneinfo import ZoneInfoNotFoundError
        from .timezones import resolve_zoneinfo

        value = self.cleaned_data["timezone"].strip()

        try:
            resolve_zoneinfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise forms.ValidationError(
                _(
                    "Неизвестный часовой пояс. "
                    "Например: Europe/Moscow или Asia/Shanghai."
                )
            )

        return value.lower()


class RouteForm(forms.ModelForm):
    class Meta:
        model = ExchangeRoute
        fields = ["name", "from_university", "to_university"]

        labels = {
            "name": _("Название маршрута"),
            "from_university": _("Отправляющий вуз"),
            "to_university": _("Принимающий вуз"),
        }

        help_texts = {
            "from_university": _(
                "Вуз, из которого отправляется студент."
            ),
            "to_university": _(
                "Вуз, в котором студент будет учиться по обмену."
            ),
        }

        widgets = {
            "name": forms.TextInput(attrs={
                "placeholder": _("Например, Москва — Касабланка"),
            }),
        }

        error_messages = {
            "name": {
                "required": _("Введите название маршрута."),
            },
            "from_university": {
                "required": _("Выберите отправляющий вуз."),
                "invalid_choice": _(
                    "Этот вуз недоступен. Выберите другой."
                ),
            },
            "to_university": {
                "required": _("Выберите принимающий вуз."),
                "invalid_choice": _(
                    "Этот вуз недоступен. Выберите другой."
                ),
            },
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        universities = University.objects.filter(
            is_archived=False,
        ).order_by("name", "pk")

        for field_name in ("from_university", "to_university"):
            self.fields[field_name].queryset = universities
            self.fields[field_name].empty_label = _("Выберите вуз")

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
                _("Отправляющий и принимающий вузы должны различаться."),
            )

        return cleaned


class ChecklistItemForm(forms.ModelForm):
    """Buddy создаёт и редактирует только пункты этапа пребывания."""

    class Meta:
        model = ChecklistItem
        fields = ["title", "stage", "display_order"]

        labels = {
            "title": _("Название пункта"),
            "stage": _("Этап обмена"),
            "display_order": _("Порядковый номер"),
        }

        help_texts = {
            "title": _("Например, проверить срок действия паспорта."),
            "stage": _("Выберите этап, к которому относится пункт."),
            "display_order": _(
                "Число от 0. Меньший номер отображается раньше. "
                "Внутри одного этапа номера не должны повторяться."
            ),
        }

        widgets = {
            "title": forms.TextInput(attrs={
                "placeholder": _("Что необходимо сделать студенту?"),
            }),
            "display_order": forms.NumberInput(attrs={
                "min": 0,
                "step": 1,
            }),
        }

        error_messages = {
            "title": {
                "required": _("Введите название пункта."),
            },
            "stage": {
                "required": _("Выберите этап обмена."),
                "invalid_choice": _("Выберите этап из списка."),
            },
            "display_order": {
                "required": _("Укажите порядковый номер."),
                "invalid": _("Введите целое число."),
                "min_value": _("Номер не может быть отрицательным."),
            },
        }

    def __init__(self, *args, buddy_mode=False, **kwargs):
        super().__init__(*args, **kwargs)

        if buddy_mode:
            del self.fields["stage"]
        else:
            self.fields["stage"].choices = [
                ("", _("Выберите этап обмена.")),
                (Stage.PREPARATION, _("Подготовка")),
                (Stage.STAY, _("Пребывание")),
                (Stage.RETURN, _("Возвращение")),
            ]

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
                    _(
                        "Этот номер уже занят на выбранном этапе. "
                        "Укажите другой."
                    ),
                )

        return cleaned

    def save(self, commit=True):
        item = super().save(commit=False)

        if "stage" not in self.fields:
            item.stage = Stage.STAY

        if commit:
            item.save()

        return item


class ParticipationForm(forms.ModelForm):
    """Студент и куратор задаются сервером."""

    class Meta:
        model = ExchangeParticipation
        fields = ["route", "current_stage"]

        labels = {
            "route": _("Маршрут обмена"),
            "current_stage": _("Этап обмена"),
        }

        help_texts = {
            "route": _(
                "Выберите маршрут между отправляющим "
                "и принимающим вузами."
            ),
            "current_stage": _(
                "Подготовка — до поездки; пребывание — во время "
                "обмена; возвращение — после поездки."
            ),
        }

        error_messages = {
            "route": {
                "required": _("Выберите маршрут обмена."),
                "invalid_choice": _(
                    "Этот маршрут недоступен. Выберите другой."
                ),
            },
            "current_stage": {
                "required": _("Выберите этап обмена."),
                "invalid_choice": _("Выберите этап из списка."),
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
        self.fields["route"].empty_label = _("Выберите маршрут")

        self.fields["current_stage"].choices = [
            ("", _("Выберите этап обмена.")),
            (Stage.PREPARATION, _("Подготовка")),
            (Stage.STAY, _("Пребывание")),
            (Stage.RETURN, _("Возвращение")),
        ]

        if self.instance.pk:
            self.fields["current_stage"].disabled = True
            self.fields["current_stage"].help_text = _(
                "Для перехода используйте кнопку "
                "«На следующий этап» в карточке студента."
            )


class AssignBuddyForm(forms.Form):
    """Выбор активного одобренного buddy."""

    buddy = forms.ModelChoiceField(
        queryset=User.objects.filter(
            role=User.Role.BUDDY,
            is_approved=True,
            is_active=True,
        ),
        label="Buddy",
        empty_label=_("Выберите buddy"),
        error_messages={
            "required": _("Выберите buddy."),
            "invalid_choice": _(
                "Этот buddy недоступен. Выберите другого."
            ),
        },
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
        label=_("Пункты чек-листа"),
        widget=forms.CheckboxSelectMultiple,
        error_messages={
            "required": _("Выберите хотя бы один пункт чек-листа."),
            "invalid_choice": _(
                "Один из выбранных пунктов недоступен. Обновите страницу."
            ),
        },
    )

    due_at = AwareDateTimeField(
        required=False,
        label=_("Срок — необязательно"),
        widget=forms.DateTimeInput(
            attrs={"type": "datetime-local"},
            format="%Y-%m-%dT%H:%M",
        ),
        help_text=_("Без срока напоминания по задаче не планируются."),
        error_messages={
            "invalid": _("Введите корректные дату и время."),
        },
    )

    def __init__(self, *args, items=None, due_tz=None, **kwargs):
        super().__init__(*args, **kwargs)

        if items is not None:
            self.fields["items"].queryset = items

        if due_tz is not None:
            self.fields["due_at"].display_tz = due_tz
            self.fields["due_at"].help_text = "%s %s" % (
                self.fields["due_at"].help_text,
                _("Время в поясе %(zone)s.") % {"zone": due_tz.key},
            )


class TaskDeadlineForm(forms.Form):
    """Изменение срока персональной задачи."""

    due_at = AwareDateTimeField(
        required=False,
        label=_("Новый срок"),
        widget=forms.DateTimeInput(
            attrs={"type": "datetime-local"},
            format="%Y-%m-%dT%H:%M",
        ),
        help_text=_(
            "Оставьте пустым, чтобы убрать срок (напоминания отменятся)."
        ),
        error_messages={
            "invalid": _("Введите корректные дату и время."),
        },
    )

    def __init__(self, *args, due_tz=None, **kwargs):
        super().__init__(*args, **kwargs)

        if due_tz is not None:
            self.fields["due_at"].display_tz = due_tz
            self.fields["due_at"].help_text = "%s %s" % (
                self.fields["due_at"].help_text,
                _("Время в поясе %(zone)s.") % {"zone": due_tz.key},
            )


class TaskSubmitForm(forms.Form):
    """Отправка задачи на проверку."""

    comment = forms.CharField(
        required=False,
        label=_("Комментарий (необязательно)"),
        widget=forms.Textarea(attrs={"rows": 3}),
    )


class TaskReviewForm(forms.Form):
    DECISIONS = (
        ("confirm", _("Подтвердить")),
        ("revise", _("Вернуть на доработку")),
    )

    decision = forms.ChoiceField(
        choices=DECISIONS,
        label=_("Решение"),
        widget=forms.RadioSelect,
        error_messages={
            "required": _("Выберите решение."),
            "invalid_choice": _("Выберите решение из списка."),
        },
    )

    comment = forms.CharField(
        required=False,
        label=_("Комментарий"),
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text=_("При возврате на доработку укажите причину."),
    )

    def clean(self):
        cleaned = super().clean()

        if (
            cleaned.get("decision") == "revise"
            and not (cleaned.get("comment") or "").strip()
        ):
            self.add_error(
                "comment",
                _("Укажите причину возврата на доработку."),
            )

        return cleaned
    


class InstructionRouteForm(forms.Form):
    route = forms.ModelChoiceField(
        queryset=ExchangeRoute.objects.none(),
        label=_("Маршрут"),
        empty_label=_("Выберите маршрут"),
    )


class InstructionForm(forms.Form):
    title = forms.CharField(
        max_length=255,
        label=_('Название инструкции'),
        widget=forms.TextInput(attrs={
            "placeholder": _('Например, подготовка к встрече с buddy'),
        }),
        error_messages={
            "required": _('Введите название инструкции.'),
        },
    )

    body = forms.CharField(
        required=False,
        label=_('Текст инструкции'),
        widget=forms.Textarea(attrs={
            "rows": 8,
            "class": "instruction-body",
            "placeholder": (
                _('Опишите последовательность действий и необходимые пояснения.')
            ),
        }),
        help_text=(
            _('Для черновика поле можно оставить пустым. Для публикации текст обязателен.')
        ),
    )

    source = forms.CharField(
        max_length=500,
        required=False,
        label=_('Источник — ссылка или название документа'),
        help_text=(
            _('Укажите, на основании чего составлена инструкция. Для публикации источник обязателен.')
        ),
    )

    verified_at = forms.DateTimeField(
        required=False,
        label=_('Дата проверки актуальности'),
        widget=forms.DateTimeInput(
            attrs={"type": "datetime-local"},
            format="%Y-%m-%dT%H:%M",
        ),
        input_formats=[
            "%Y-%m-%dT%H:%M",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M",
        ],
        help_text=(
            _('Когда содержание сверили с источником. Для публикации дата обязательна.')
        ),
    )


class ProblemCategoryForm(forms.Form):
    name = forms.CharField(max_length=255, label=_('Название категории'))
    description = forms.CharField(widget=forms.Textarea, required=False,
                                  label=_('Описание'))
    display_order = forms.IntegerField(min_value=0, initial=0,
                                       label=_('Порядок отображения'))
    is_active = forms.BooleanField(required=False, initial=True,
                                   label=_('Активна'))


class ResponsibleContactForm(forms.Form):
    name = forms.CharField(max_length=255, label=_('Имя или служба'))
    responsibility = forms.CharField(
        max_length=500, required=False, label=_('Зона ответственности'))
    contact_type = forms.CharField(
        max_length=50, label=_('Тип связи'),
        help_text=_('email, telegram, phone или ссылка (url)'))
    contact_value = forms.CharField(max_length=255, label=_('Значение связи'))
    work_schedule = forms.CharField(
        widget=forms.Textarea, required=False, label=_('График работы'),
        help_text=_('Свободный текст с часами и часовым поясом'))
    is_active = forms.BooleanField(required=False, initial=True,
                                   label=_('Активен'))


class HelpRoutingForm(forms.Form):
    category = forms.ModelChoiceField(
        queryset=ProblemCategory.objects.none(), label=_('Категория'))
    contact = forms.ModelChoiceField(
        queryset=ResponsibleContact.objects.none(), required=False,
        label=_('Контакт (необязательно)'))
    first_steps = forms.CharField(widget=forms.Textarea, required=False,
                                  label=_('Первые действия'))
    priority = forms.IntegerField(min_value=0, initial=0, label=_('Приоритет'))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["category"].queryset = (
            ProblemCategory.objects.filter(is_active=True)
            .order_by("display_order", "name"))
        self.fields["contact"].queryset = (
            ResponsibleContact.objects.filter(is_active=True)
            .order_by("name"))