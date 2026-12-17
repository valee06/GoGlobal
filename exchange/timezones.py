"""Часовые пояса отображения сроков по этапу обмена.

Даты в БД хранятся в UTC (USE_TZ=True). Студент видит сроки в поясе
вуза, где находится на соответствующем этапе: preparation и return —
отправляющий вуз, stay — принимающий. Пояс применяется только при
отображении и при вводе срока из формы.
"""
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from .models import Stage


@lru_cache(maxsize=1)
def _zones_by_lowercase():
    return {key.lower(): key for key in sorted(available_timezones())}


def resolve_zoneinfo(value):
    key = _zones_by_lowercase().get(value.strip().lower())
    if key is None:
        raise ZoneInfoNotFoundError(value)
    return ZoneInfo(key)


def stage_zoneinfo(route, stage):
    """Пояс вуза, в котором находится студент на данном этапе."""
    university = (route.to_university if stage == Stage.STAY
                  else route.from_university)
    return resolve_zoneinfo(university.timezone)


def task_zoneinfo(task):
    """Пояс отображения срока задачи — по этапу её пункта чек-листа."""
    return stage_zoneinfo(task.participation.route, task.item.stage)