"""Read-only reminder history for the current student. Does not send messages."""
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from accounts.models import User
from .models import Reminder


@never_cache
@login_required
@require_GET
def mine(request):
    user = request.user
    if not (user.role == User.Role.STUDENT and user.is_active and user.is_approved):
        return render(request, "auth/form.html", {
            "heading": _("Недостаточно прав"),
            "message": _("Это действие вам недоступно."),
        }, status=403)
    if not user.profile_complete:
        return redirect("profile_student")
    reminders = list(Reminder.objects.filter(
        task__participation__student=user,
        is_archived=False,
    ).select_related(
        "task__item", "task__participation__route",
    ).order_by("-scheduled_at", "-pk")[:100])
    return render(request, "reminders/mine.html", {
        "reminders": reminders,
        "planning_enabled": getattr(settings, "REMINDERS_PLANNING_ENABLED", False),
    })
