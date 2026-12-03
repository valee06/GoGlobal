"""Pure reminder time calculation; no database writes or email sending."""
from datetime import datetime, timedelta, timezone


def as_utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("aware_datetime_required")
    return value.astimezone(timezone.utc)


def calculate_scheduled_at(
    due_at: datetime | None,
    *,
    now: datetime,
    lead_time: timedelta = timedelta(hours=24),
) -> datetime | None:
    """Рассчитать UTC-время доступности напоминания для обработки."""
    current = as_utc(now)

    if (
        not isinstance(lead_time, timedelta)
        or lead_time < timedelta(0)
    ):
        raise ValueError("invalid_lead_time")

    if due_at is None:
        return None

    deadline = as_utc(due_at)

    try:
        planned = deadline - lead_time
    except OverflowError as exc:
        raise ValueError("scheduled_time_out_of_range") from exc

    return max(planned, current)