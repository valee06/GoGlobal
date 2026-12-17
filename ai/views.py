"""UI integration with the existing knowledge and budget contracts."""

import re
from time import monotonic

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

from accounts.analytics import ai_goal, ai_outcome
from accounts.models import User
from exchange.models import ExchangeParticipation
from exchange.permissions import can_view_participation, is_active_buddy
from exchange.services import (
    AI_CONTEXT_MAX_CHARS, ai_help_context, ai_knowledge_context,
    published_instructions,
    tasks_for_participation,
)
from exchange.timezones import task_zoneinfo

from .budget import generate_with_budget
from .configuration import build_adapter
from .deadlines import deadline_task_title, deadline_title_matches
from .forms import QuestionForm
from .platform_help import PLATFORM_SOURCE_ID, platform_help
from .yandex import Result


CONTEXT_IDS = re.compile(r"^\[([0-9]+)\] ", re.MULTILINE)
ANSWER_IDS = re.compile(r"\[([0-9]+)\]")
PLATFORM_CITATION = re.compile(r"[ \t]*\[0+\]")


def _can_use_assistant(user):
    """AI access is separate from permission to view an exchange participation."""
    return (
        user.is_authenticated
        and user.is_active
        and user.is_approved
        and user.role in (User.Role.STUDENT, User.Role.BUDDY)
    )


def _denied(request):
    return render(request, "auth/form.html", {
        "heading": _("Недостаточно прав"),
        "message": _("Это действие вам недоступно."),
    }, status=403)


def _source(instruction):
    url = ""
    candidate = instruction.source.strip()
    try:
        URLValidator(schemes=["https", "http"])(candidate)
        url = candidate
    except ValidationError:
        pass
    return {
        "id": instruction.pk,
        "title": instruction.title,
        "source": instruction.source,
        "verified_at": instruction.verified_at,
        "url": url,
    }


def _fallback(reason):
    if reason == "disabled":
        return _("ИИ-помощник пока выключен. Используйте инструкции или обратитесь к ответственному.")
    if reason in {"not_configured", "configuration_error", "authentication_failed", "access_denied"}:
        return _("ИИ-помощник пока недоступен. Используйте инструкции или обратитесь к ответственному.")
    if reason == "no_context":
        return _("Для этого маршрута пока нет актуальных опубликованных материалов для ответа. Обратитесь к куратору.")
    if reason == "no_supported_answer":
        return _("В опубликованных инструкциях маршрута нет подтверждённого ответа. Перейдите в раздел «К кому обратиться».")
    if reason in {"request_limit_reached", "quota_or_rate_limit"}:
        return _("Достигнут лимит запросов к ИИ. Используйте инструкции или обратитесь к ответственному.")
    if reason in {"timeout", "network_error", "provider_unavailable"}:
        return _("Не удалось получить ответ от ИИ. Попробуйте позже или обратитесь к ответственному.")
    if reason in {"answer_without_sources", "unknown_sources"}:
        return _("Не удалось связать ответ с материалами маршрута. Вместо неподтверждённого ответа откройте инструкции или обратитесь к ответственному.")
    return _("ИИ не смог подготовить полный ответ с источниками. Используйте инструкции или обратитесь к ответственному.")


@never_cache
@login_required
@require_http_methods(["GET"])
def workspace(request):
    user = request.user
    if not _can_use_assistant(user):
        return _denied(request)
    participations = ExchangeParticipation.objects.filter(
        is_completed=False, route__is_archived=False,
    ).select_related("student", "route", "curator")
    if user.role == User.Role.STUDENT and user.is_active and user.is_approved:
        if not user.profile_complete:
            return redirect("profile_student")
        participations = participations.filter(student=user)
    elif is_active_buddy(user):
        participations = participations.filter(
            buddy_assignments__buddy=user,
            buddy_assignments__ended_at__isnull=True,
        ).distinct()
    else:
        return _denied(request)
    participations = list(participations.order_by("student__email", "pk"))
    if user.role == User.Role.STUDENT and participations:
        return redirect("ai:ask", participation_pk=participations[0].pk)
    return render(request, "ai/workspace.html", {"participations": participations})


@never_cache
@sensitive_post_parameters("question")
@login_required
@require_http_methods(["GET", "POST"])
def ask(request, participation_pk):
    if not _can_use_assistant(request.user):
        return _denied(request)
    participation = get_object_or_404(
        ExchangeParticipation.objects.select_related(
            "route__from_university", "route__to_university", "student", "curator",
        ),
        pk=participation_pk, is_completed=False, route__is_archived=False,
    )
    if not can_view_participation(request.user, participation):
        return _denied(request)
    if request.user.role == User.Role.STUDENT and not request.user.profile_complete:
        return redirect("profile_student")

    started = monotonic()
    if request.method == "GET":
        ai_goal(request, "ai_opened")
    now = timezone.now()
    language = getattr(request, "ui_language", "ru")
    guide = platform_help(request.user, language)
    # Проверенные контакты помощи — отдельный слой контекста с теми же
    # правилами показа, что у страницы «К кому обратиться».
    help_context, help_sources = ai_help_context(
        participation.route, curator=participation.curator, now=now,
    )
    route_context = ai_knowledge_context(
        participation.route, now=now,
        max_chars=(AI_CONTEXT_MAX_CHARS - len(guide)
                   - len(help_context) - 4),
    )
    context = "\n\n".join(filter(None, (guide, help_context, route_context)))
    allowed_ids = {
        int(value) for value in CONTEXT_IDS.findall(route_context)
    } | {source["id"] for source in help_sources}
    materials = help_sources + [
        _source(item)
        for item in published_instructions(participation.route, for_ai=True, now=now).order_by("id")
        if item.pk in allowed_ids
    ]
    has_route_materials = bool(materials)
    allowed_ids.add(PLATFORM_SOURCE_ID)
    try:
        adapter = build_adapter()
        adapter.language = language
    except ValueError:
        adapter = None
    enabled = adapter is not None and adapter.config.enabled
    form = QuestionForm(request.POST if request.method == "POST" else None)
    answer = ""
    answer_sources = []
    fallback = ""
    answered_at = None
    task_question = False
    task_title = None
    task_matches = []
    task_timezone = None
    if request.method == "POST" and form.is_valid():
        ai_goal(request, "ai_question_sent")
        question = form.cleaned_data["question"]
        task_title = deadline_task_title(question)
        task_question = task_title is not None
        if task_question:
            task_matches = [
                task for task in tasks_for_participation(request.user, participation)
                if not task_title or deadline_title_matches(task_title, task.item.title)
            ]
            if len(task_matches) == 1:
                task_timezone = task_zoneinfo(task_matches[0])
        elif adapter is None:
            result = Result("configuration_error")
        else:
            result = generate_with_budget(
                adapter=adapter,
                question=question,
                context=context,
            )
        if not task_question and result.reason == "ok":
            cited_ids = {int(value) for value in ANSWER_IDS.findall(result.text)}
            if not cited_ids:
                result = Result("answer_without_sources")
            elif not cited_ids.issubset(allowed_ids):
                result = Result("unknown_sources")
            else:
                answer = result.text
                if PLATFORM_SOURCE_ID in cited_ids:
                    answer = PLATFORM_CITATION.sub("", answer).strip()
                answer_sources = [item for item in materials if item["id"] in cited_ids]
                answered_at = timezone.now()
        if not task_question and result.reason != "ok":
            fallback = _fallback(result.reason)
        ai_outcome(
            request, reason=None if task_question else result.reason,
            task_count=len(task_matches) if task_question else None,
            elapsed=monotonic() - started,
        )
    return render(request, "ai/question.html", {
        "participation": participation,
        "form": form,
        "ai_enabled": enabled,
        "materials": materials,
        "has_route_materials": has_route_materials,
        "answer": answer,
        "answer_sources": answer_sources,
        "answered_at": answered_at,
        "fallback": fallback,
        "task_question": task_question,
        "task_title_missing": task_title == "",
        "task_matches": task_matches,
        "task_timezone": task_timezone,
    })
