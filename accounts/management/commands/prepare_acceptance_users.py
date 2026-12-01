"""Prepare login credentials only in the local acceptance database."""

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction


class Command(BaseCommand):
    help = "Подготовить вход для синтетических аккаунтов локального стенда."

    def handle(self, *args, **options):
        database = connection.settings_dict

        if (
            database["NAME"] != "goglobal_acceptance"
            or database["USER"] != "acceptance"
            or not settings.DEBUG
            or settings.EMAIL_BACKEND
            != "django.core.mail.backends.locmem.EmailBackend"
        ):
            raise CommandError(
                "Команда разрешена только на локальном acceptance-стенде "
                "с отключённой отправкой почты."
            )

        expected = {
            "d10-curator@example.invalid": "curator",
            "d10-buddy@example.invalid": "buddy",
        }
        expected.update({
            f"d10-student-{number:02d}@example.invalid": "student"
            for number in range(1, 11)
        })

        User = get_user_model()
        password = "Acceptance123!"

        with transaction.atomic():
            users = list(
                User.objects.select_for_update()
                .filter(email__in=expected)
                .order_by("role", "email")
            )

            if len(users) != len(expected):
                raise CommandError(
                    "Не найдены все 12 тестовых аккаунтов. "
                    "Сначала загрузите контрольную фикстуру."
                )

            for user in users:
                if (
                    user.role != expected[user.email]
                    or not user.is_active
                    or not user.is_approved
                    or not user.email_verified
                ):
                    raise CommandError(
                        "Состояние тестовых аккаунтов не соответствует фикстуре. "
                        "Изменения отменены."
                    )

            changed = 0
            for user in users:
                if not user.check_password(password):
                    user.set_password(password)
                    user.save(update_fields=["password"])
                    changed += 1

        for user in users:
            self.stdout.write(f"{user.role}: {user.email}")

        self.stdout.write(self.style.SUCCESS(
            f"Готово. Аккаунтов: {len(users)}, обновлено паролей: {changed}."
        ))
        self.stdout.write(f"Локальный тестовый пароль: {password}")