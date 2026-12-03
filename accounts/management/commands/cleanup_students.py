import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from accounts.models import AuditEvent, User
from accounts.privacy import anonymize_student
from exchange.models import ExchangeParticipation


def scheduled_student_ids():
    events = AuditEvent.objects.filter(
        operation="privacy.cleanup_scheduled",
        result=AuditEvent.Result.SUCCESS,
    ).values_list("object_type", "object_id", "reason_code")

    student_ids = set()
    participation_ids = set()

    for object_type, object_id, reason_code in events:
        if not (object_id.isascii() and object_id.isdecimal()):
            raise CommandError("Некорректный ID в журнале очистки.")

        if (object_type, reason_code) == ("user", "consent_revoked"):
            student_ids.add(int(object_id))
        elif (object_type, reason_code) == ("participation", "exchange_completed"):
            participation_ids.add(int(object_id))
        else:
            raise CommandError("Неизвестный тип запроса на очистку.")

    participations = ExchangeParticipation.objects.in_bulk(participation_ids)
    if participation_ids - participations.keys():
        raise CommandError("В журнале есть запрос для отсутствующего участия.")

    student_ids.update(p.student_id for p in participations.values())
    return student_ids


def read_replay_ids(path):
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise CommandError("Не удалось прочитать выгрузку очистки.") from None

    if not isinstance(payload, dict) or payload.get("version") != 1:
        raise CommandError("Неподдерживаемый формат выгрузки очистки.")

    student_ids = payload.get("student_ids")
    if not isinstance(student_ids, list) or any(
        type(pk) is not int or pk < 1 for pk in student_ids
    ):
        raise CommandError("Некорректный список ID в выгрузке очистки.")

    return set(student_ids)


class Command(BaseCommand):
    help = "Обработать запросы на обезличивание или повторить их после восстановления."

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--export", action="store_true")
        mode.add_argument("--replay", metavar="PATH")
        parser.add_argument("--apply", action="store_true")

    def handle(self, *args, **options):
        replay_path = options["replay"]

        if options["export"] and options["apply"]:
            raise CommandError("Используй --export отдельно от --apply.")

        if replay_path:
            if connection.settings_dict["NAME"] != "goglobal_restore":
                raise CommandError("Повторная очистка доступна в базе goglobal_restore.")
            student_ids = read_replay_ids(replay_path)
        else:
            student_ids = scheduled_student_ids()

        if options["export"]:
            student_ids.update(User.objects.filter(
                role=User.Role.STUDENT,
                anonymized_at__isnull=False,
            ).values_list("pk", flat=True))
            self.stdout.write(json.dumps({
                "version": 1,
                "student_ids": sorted(student_ids),
            }))
            return

        users = User.objects.in_bulk(student_ids)
        missing = student_ids - users.keys()

        if missing and not replay_path:
            raise CommandError("В журнале есть запрос для отсутствующего студента.")
        if any(user.role != User.Role.STUDENT for user in users.values()):
            raise CommandError("Один из запросов указывает на пользователя другой роли.")

        pending = sorted(
            user.pk for user in users.values() if user.anonymized_at is None
        )

        if not options["apply"]:
            self.stdout.write(
                f"Ожидают очистки: {len(pending)}. Отсутствуют в БД: {len(missing)}."
            )
            return

        cleaned = sum(anonymize_student(pk) for pk in pending)
        self.stdout.write(f"Очищено: {cleaned}. Отсутствуют в БД: {len(missing)}.")