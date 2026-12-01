"""Часовые пояса отображения сроков по этапу обмена.

Даты в БД хранятся в UTC (USE_TZ=True). Студент видит сроки в поясе
вуза, где находится на соответствующем этапе: preparation и return —
отправляющий вуз, stay — принимающий. Пояс применяется только при
отображении и при вводе срока из формы.
"""
from zoneinfo import ZoneInfo

from .models import Stage


def stage_zoneinfo(route, stage):
    """Пояс вуза, в котором находится студент на данном этапе."""
    university = (route.to_university if stage == Stage.STAY
                  else route.from_university)
    return ZoneInfo(university.timezone)


def task_zoneinfo(task):
    """Пояс отображения срока задачи — по этапу её пункта чек-листа."""
    return stage_zoneinfo(task.participation.route, task.item.stage)