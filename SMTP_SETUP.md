# Предупреждения о резервировании GoGlobal через SMTP

Замените в проекте backup/backup.py и docker-compose.backup.yml файлами из этого
архива. Скопируйте tests/test_backup_smtp.py в tests/. Остальные файлы проекта,
включая backup/Dockerfile и существующие .env, оставьте на месте.

По умолчанию отправитель — noreplygoglobal@yandex.ru, получатель —
goglobal.care@yandex.ru. SMTP используется, когда задан BACKUP_SMTP_HOST.
Если он пустой, сохраняется прежняя отправка через webhook. При ошибке SMTP
автоматического повтора нет: неоднозначный исход может привести к дублированию.

## Настройки

Compose использует EMAIL_HOST, EMAIL_PORT, EMAIL_HOST_USER, EMAIL_HOST_PASSWORD,
EMAIL_USE_TLS и EMAIL_USE_SSL из существующего .env. Проверьте их имена в вашем
проекте: переменные с другими именами не подхватятся автоматически.
EMAIL_BACKEND не используется: отправка выполняется напрямую через smtplib.
Mailpit подходит только для локального просмотра; для письма на внешний ящик
нужны настройки реально работающего SMTP, который отправляет коды подтверждения.

При необходимости переопределите значения в .env.backup:

```dotenv
BACKUP_SMTP_HOST=ваш-действующий-smtp-host
BACKUP_SMTP_PORT=587
BACKUP_SMTP_USER=noreplygoglobal@yandex.ru
BACKUP_SMTP_PASSWORD='ваш действующий SMTP-пароль приложения'
BACKUP_SMTP_FROM=noreplygoglobal@yandex.ru
BACKUP_SMTP_TO=goglobal.care@yandex.ru
BACKUP_SMTP_USE_TLS=1
BACKUP_SMTP_USE_SSL=0
```

Это пример для STARTTLS. Если работающий SMTP использует неявный TLS на 465,
задайте порт 465, BACKUP_SMTP_USE_TLS=0 и BACKUP_SMTP_USE_SSL=1.
Не включайте оба режима одновременно. Проверка сертификата обязательна.
Пароль получателя не нужен. Пароли и .env не отправляйте в Git или чат.

## Применение

Из корня проекта:

```sh
python -m unittest discover -s tests -v
docker compose --env-file .env --env-file .env.backup \
  -f docker-compose.yml -f docker-compose.backup.yml config --quiet
docker compose --env-file .env --env-file .env.backup \
  -f docker-compose.yml -f docker-compose.backup.yml \
  up -d --build --no-deps db-backup
```

Проверьте наличие конфигурации без вывода значений и секретов:

```sh
docker compose --env-file .env --env-file .env.backup \
  -f docker-compose.yml -f docker-compose.backup.yml \
  exec db-backup python3 -c 'import os; names=("BACKUP_SMTP_HOST","BACKUP_SMTP_USER","BACKUP_SMTP_PASSWORD","BACKUP_SMTP_FROM","BACKUP_SMTP_TO"); print("\n".join(n + ": " + ("задано" if os.getenv(n) else "НЕ ЗАДАНО") for n in names))'
```

## Проверка на реальном SMTP

Следующая команда имитирует отказ БД только для одного запуска. Она отправит
одно реальное предупреждение на goglobal.care@yandex.ru. Обычный планировщик
продолжает работать со своими настройками.

```sh
docker compose --env-file .env --env-file .env.backup \
  -f docker-compose.yml -f docker-compose.backup.yml \
  exec -e PGPORT=1 db-backup \
  python3 /opt/goglobal-backup/backup.py --run-once
echo "Код завершения: $?"
tail -n 6 "$HOME/goglobal-backups/logs/backup.jsonl"
```

Ожидается код 1: резервирование намеренно завершилось ошибкой.
backup.failed подтверждает отказ БД; backup.alert_succeeded означает, что SMTP
принял письмо. Это не подтверждает доставку или прочтение: проверьте входящие
и спам получателя. backup.alert_failed означает, что отправка не подтверждена.
Письмо содержит только UTC-время, ID события и безопасный код ошибки.

## Проверено

13 модульных тестов на Python 3.12: прежние 6 тестов резервирования и 7 тестов
SMTP/конфигурации. SMTP, GPG и PostgreSQL в этих тестах подменены.
Реальная отправка и пересборка Docker в окружении пользователя ещё не проверены.
Задание D06-3 также требует проверки расписания, очистки старых копий и
независимой приёмки. Восстановление относится к FR-40 и не добавлено этим пакетом.
