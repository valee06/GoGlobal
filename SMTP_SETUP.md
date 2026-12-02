# SMTP-оповещения о сбоях резервирования

Оповещения отправляет сервис `db-backup`.
При заданном `BACKUP_SMTP_HOST` используется SMTP,
иначе — `BACKUP_ALERT_WEBHOOK_URL`.

## Настройки

В `.env.backup` укажите действующие параметры SMTP:

```dotenv
BACKUP_SMTP_HOST=<SMTP-хост>
BACKUP_SMTP_PORT=587
BACKUP_SMTP_USER=noreplygoglobal@yandex.ru
BACKUP_SMTP_PASSWORD='<SMTP-пароль приложения>'
BACKUP_SMTP_FROM=noreplygoglobal@yandex.ru
BACKUP_SMTP_TO=goglobal.care@yandex.ru
BACKUP_SMTP_USE_TLS=1
BACKUP_SMTP_USE_SSL=0
```

Для SSL на порту 465: `BACKUP_SMTP_USE_TLS=0`,
`BACKUP_SMTP_USE_SSL=1`. Оба режима одновременно включать нельзя.

Если соответствующие параметры не заданы, Compose использует
`EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`,
`EMAIL_USE_TLS`, `EMAIL_USE_SSL` из `.env`.
`EMAIL_BACKEND` не используется.

`FROM` — отправитель, `TO` — получатель.
Секретные env-файлы не включаются в Git.

## Запуск

При работающей БД, из корня проекта:

```sh
docker compose --env-file .env --env-file .env.backup \
  -f docker-compose.yml -f docker-compose.backup.yml \
  up -d --build --no-deps db-backup
```

## Проверка оповещения

Команда намеренно вызывает сбой и отправляет реальное предупреждение:

```sh
docker compose --env-file .env --env-file .env.backup \
  -f docker-compose.yml -f docker-compose.backup.yml \
  exec -e PGPORT=1 db-backup \
  python3 /opt/goglobal-backup/backup.py --run-once
```

Ожидается код 1. Журнал: `BACKUP_HOST_DIR/logs/backup.jsonl`.

- `backup.failed` — сбой резервирования.
- `backup.alert_succeeded` — SMTP-сервер принял предупреждение.
- `backup.alert_failed` — отправка не подтверждена.

Принятие сервером не подтверждает доставку или прочтение.