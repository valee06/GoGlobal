from django.utils import timezone

from accounts.models import User
from .models import ExchangeParticipation
from .timezones import stage_zoneinfo


class StageTimezoneMiddleware:
    """Страницы студента отображают даты в поясе его текущего этапа.

    Для куратора и buddy единый пояс страницы не определён (они видят
    задачи разных участий) — там пояс выставляется поэлементно через
    display_tz в шаблоне.
    """
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = request.user
        activated = False
        if (user.is_authenticated and user.is_active
                and user.role == User.Role.STUDENT):
            participation = (ExchangeParticipation.objects
                             .select_related("route__from_university",
                                             "route__to_university")
                             .filter(student=user, is_completed=False)
                             .first())
            if participation is not None:
                timezone.activate(stage_zoneinfo(
                    participation.route, participation.current_stage))
                activated = True
        try:
            return self.get_response(request)
        finally:
            if activated:
                timezone.deactivate()