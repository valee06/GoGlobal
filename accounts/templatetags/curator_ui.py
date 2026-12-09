"""Read-only data for the curator layout. Business views and writes are unchanged."""
from django import template
from django.db.models import F, Prefetch
from django.utils import timezone

from exchange.models import BuddyAssignment, ExchangeParticipation, PersonalTask, Stage, TaskStatus
from exchange.permissions import can_view_task, is_active_curator, is_responsible_for_task
from exchange.services import stage_progress
from reminders.models import Reminder, ReminderStatus
from exchange.timezones import task_zoneinfo

register = template.Library()


def _profiles(user):
    # Same student selection, active participations and progress as student_list.
    participations = ExchangeParticipation.objects.filter(is_completed=False).select_related("route").prefetch_related(
        Prefetch("buddy_assignments", queryset=BuddyAssignment.objects.filter(ended_at__isnull=True).select_related("buddy"), to_attr="ui_buddy_assignments")
    )
    profiles = list(user.students.filter(user__email_verified=True).select_related("user").prefetch_related(
        Prefetch("user__participations", queryset=participations, to_attr="active_participations")
    ).order_by("user__email"))
    for profile in profiles:
        for participation in profile.user.active_participations:
            stats = stage_progress(participation)
            participation.ui_progress = [{"label": Stage(s).label, **stats[s]} for s in Stage.values]
    return profiles


@register.filter
def current_progress(participation):
    label = participation.get_current_stage_display()
    return next((row for row in getattr(participation, "ui_progress", []) if row["label"] == label), None)


@register.simple_tag(takes_context=True)
def curator_workspace(context):
    request = context.get("request")
    if request is None or not is_active_curator(request.user) or context.get("hide_header"):
        return None
    if hasattr(request, "_curator_workspace"):
        return request._curator_workspace
    user = request.user
    match = request.resolver_match
    name = match.url_name if match else ""
    namespace = match.namespace if match else ""
    section = request.GET.get("section", "students") if name == "home" else "students"
    if section not in {"students", "exchange", "notifications", "help", "settings"}:
        section = "students"
    if name != "home":
        if name in {"notification_preferences", "consent_revoke"}:
            section = "settings"
        elif name == "task_review_queue" or name.startswith("task_") or name == "participation_tasks":
            section = "notifications"
        elif namespace == "exchange" and name.startswith(("university_", "route_", "checklist_", "instruction_", "review_due")):
            section = "exchange"
        elif namespace == "exchange" and name.startswith(("category_", "contact_", "routing", "help_")):
            section = "help"
    # Mirror the existing queue, including current stage and responsibility checks.
    candidates = PersonalTask.objects.filter(
        status=TaskStatus.AWAITING_CONFIRMATION, is_archived=False,
        participation__is_completed=False, participation__curator=user,
        item__stage=F("participation__current_stage"),
    ).select_related("item", "participation__student", "participation__route").order_by("submitted_at", "pk")
    queue = [task for task in candidates if can_view_task(user, task) and is_responsible_for_task(user, task)]
    reminders = list(Reminder.objects.filter(
        task__participation__curator=user,
        task__participation__is_completed=False,
        task__is_archived=False, is_archived=False,
        status__in=[ReminderStatus.SCHEDULED, ReminderStatus.PROCESSING],
        source_due_at=F("task__due_at"),
    ).select_related("task__item", "task__participation__student", "task__participation__route").order_by("scheduled_at", "pk"))
    # Reuse object permissions rather than exposing another curator's records.
    reminders = [reminder for reminder in reminders if can_view_task(user, reminder.task)]
    for reminder in reminders:
        reminder.display_tz = task_zoneinfo(reminder.task)
    data = {"section": section, "review_count": len(queue), "review_tasks": queue,
            "reminder_count": len(reminders), "reminders": reminders, "now": timezone.now()}
    if name == "home" and section == "students":
        data["profiles"] = _profiles(user)
    if name == "home" and section == "settings":
        from accounts.notification_preferences import NotificationPreferencesForm
        data["preferences_form"] = NotificationPreferencesForm(initial={
            "notification_channel": user.notification_channel,
            "notification_address": user.notification_address,
            "notifications_enabled": user.notifications_enabled,
        })
    request._curator_workspace = data
    return data
