"""Точка интеграции с планировщиком напоминаний .

Пока модуль планировщика не добавлен в проект, вызов безопасно
пропускается; после его появления ничего менять не нужно.

Ошибки планировщика не должны ронять доменную операцию: напоминания
восстанавливаются по аудиту,
поэтому любое исключение подавляется и фиксируется в логе.
"""

import logging


logger = logging.getLogger("accounts")


def recalculate_reminders(task_id):
    """Пересчитать расписание напоминаний одной задачи."""
    try:
        from reminders.services import recalculate_reminders as _impl
    except ImportError:
        logger.info(
            "reminders: планировщик ещё не подключён, пересчёт пропущен "
            "(task_id=%s)", task_id)
        return
    try:
        _impl(task_id)
    except Exception:
        logger.exception(
            "reminders: ошибка пересчёта расписания (task_id=%s)", task_id)