from django import forms
from django.utils.translation import gettext_lazy as _


class QuestionForm(forms.Form):
    question = forms.CharField(
        label=_("Ваш вопрос"),
        max_length=2000,
        strip=True,
        widget=forms.Textarea(attrs={"rows": 5, "maxlength": 2000}),
        help_text=_("Задайте вопрос об обмене по выбранному маршруту. До 2000 символов."),
        error_messages={
            "required": _("Введите вопрос."),
            "max_length": _("Вопрос должен содержать не более 2000 символов."),
        },
    )
