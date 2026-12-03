# Изолированное восстановление PostgreSQL

Учебное восстановление PostgreSQL 17 использует отдельный том
и внутреннюю сеть. Web и почтовые обработчики не запускаются.
Рабочая БД не переключается и не перезаписывается.

## Подготовка

Необходимы:
- `.env.backup`: `BACKUP_HOST_DIR` и `BACKUP_ENCRYPTION_PASSPHRASE`;
- `.env.restore`: отдельный `RESTORE_POSTGRES_PASSWORD`;
- успешная совместимая копия базы `goglobal` не старше 7 дней;
- пустая целевая база `goglobal_restore`.

Env-файлы не включаются в Git.
Каталог копий подключается только для чтения.

## Восстановление

Из корня проекта укажите точное имя выбранного manifest-файла:

```sh
RESTORE_MANIFEST=goglobal_YYYYMMDDTHHMMSSZ_ID.manifest.json

docker compose --env-file .env.backup --env-file .env.restore \
  -f docker-compose.restore.yml \
  run --rm --build restore "$RESTORE_MANIFEST"
```

Успех: код 0 и `restore.technical_succeeded`.
При ошибке не переходите к дальнейшим шагам.

Проверяются размеры, SHA-256, расшифровка, читаемость архива,
базовая совместимость схемы и пустота целевой БД.
Восстановление выполняется одной транзакцией.
Заполненная база не перезаписывается: `target_not_empty`.

## Проверка данных

```sh
docker compose --env-file .env.backup --env-file .env.restore \
  -f docker-compose.restore.yml \
  exec -T db-restore \
  psql -X -U restore_operator -d goglobal_restore \
  < backup/verify_restore.sql
```

Успех: код 0 и `restore.validation_passed`.

Журнал: `BACKUP_HOST_DIR/logs/restore.jsonl`, права 600.
Начало и результат связаны общим `event_id`.
Если начальная запись недоступна, восстановление не запускается.

## Ограничения

Кластерные роли, исходные владельцы и ACL не применяются.
Владельцем объектов становится `restore_operator`.

`released=false` означает, что техническое восстановление
не разрешает открывать доступ пользователям.

До переключения приложения необходимы:
- повторная очистка удалений и обезличиваний после даты копии
  по актуальному защищённому журналу;
- проверка очистки, входа и прикладных прав;
- проверка состояний напоминаний без повторных отправок.

При отсутствии команды очистки или журнала доступ остаётся закрытым.

## Повторная очистка после восстановления

В окружении рабочей базы `python manage.py cleanup_students` показывает
число ожидающих запросов. Команда проекта регулярно обрабатывает их
через `python manage.py cleanup_students --apply`.

Актуальную выгрузку очистки храните в закрытом каталоге вне рабочей БД
и вне восстанавливаемой копии. Для её создания в окружении рабочей базы:

```sh
umask 077
python manage.py cleanup_students --export > /secure/path/cleanup.json
```

После восстановления выполните следующие команды в Django-окружении,
подключённом к изолированной базе `goglobal_restore`. Для расшифровки
серверных сессий используйте исходный ключ подписи Django.

```sh
python manage.py migrate
python manage.py cleanup_students --replay /secure/path/cleanup.json
python manage.py cleanup_students --replay /secure/path/cleanup.json --apply
```

Первый вызов `--replay` показывает число записей для очистки. Второй
применяет очистку. Если актуальной выгрузки нет или команда завершилась
с ошибкой, доступ к восстановленной базе остаётся закрытым.

## Дополнительные проверки

Только в учебном стенде:

```sh
python backup/test_restore_roundtrip.py
python backup/test_restore_rejections.py
```

Для наполнения стенда используется `backup/seed_restore_test.sql`.
Roundtrip создаёт `goglobal_restore_roundtrip`; существующую БД
он не удаляет и при повторном запуске отказывает.

Не используйте `--remove-orphans` для этого Compose-файла:
основные сервисы могут быть отмечены как orphan-контейнеры.