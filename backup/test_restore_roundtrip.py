"""Run from the project root. Only db-restore is used."""
import json
import subprocess
import sys

SOURCE = "goglobal_restore"
TARGET = "goglobal_restore_roundtrip"

BASE = [
    "docker", "compose",
    "--env-file", ".env.backup",
    "--env-file", ".env.restore",
    "-f", "docker-compose.restore.yml",
    "exec", "-T", "db-restore",
]


def command(args):
    result = subprocess.run(
        BASE + args,
        capture_output=True,
        text=True,
        timeout=600,
    )
    if result.returncode:
        # Не выводим содержимое БД или полный вывод утилит.
        raise RuntimeError("isolated_database_command_failed")
    return result.stdout.strip()


def query(database, text):
    return command([
        "psql", "-X",
        "-U", "restore_operator",
        "-d", database,
        "-v", "ON_ERROR_STOP=1",
        "-At", "-c", text,
    ])


def snapshot(database):
    tables = query(
        database,
        "SELECT tablename FROM pg_tables "
        "WHERE schemaname='public' ORDER BY tablename",
    ).splitlines()

    result = {}
    for table in tables:
        identifier = '"' + table.replace('"', '""') + '"'

        # Сравниваем количество и отпечаток строк без вывода самих данных.
        # Порядок строк при восстановлении не имеет значения.
        result[table] = query(
            database,
            "SELECT count(*)::text || ':' || "
            "coalesce(md5(string_agg(digest, '' ORDER BY digest)), md5('')) "
            "FROM (SELECT md5(row_to_json(t)::text) AS digest "
            f"FROM public.{identifier} t) rows",
        )

    return result


def main():
    if query(SOURCE, "SELECT current_database()") != SOURCE:
        raise RuntimeError("wrong_source_database")

    exists = query(
        SOURCE,
        "SELECT count(*) FROM pg_database "
        f"WHERE datname='{TARGET}'",
    )
    if exists != "0":
        raise RuntimeError("roundtrip_database_already_exists")

    expected = snapshot(SOURCE)
    if not expected:
        raise RuntimeError("source_has_no_tables")

    command([
        "sh", "-eu", "-c",
        '''
umask 077
workdir=$(mktemp -d /tmp/d07-roundtrip.XXXXXX)
trap 'rm -f "$workdir/database.dump"; rmdir "$workdir"' EXIT

pg_dump --no-password \
  -U restore_operator \
  -d goglobal_restore \
  --format=custom \
  --file="$workdir/database.dump"

pg_restore --list "$workdir/database.dump" >/dev/null

createdb --no-password \
  -U restore_operator \
  --template=template0 \
  goglobal_restore_roundtrip

pg_restore --no-password \
  -U restore_operator \
  -d goglobal_restore_roundtrip \
  --exit-on-error \
  --single-transaction \
  --no-owner \
  --no-privileges \
  --no-tablespaces \
  "$workdir/database.dump"
''',
    ])

    actual = snapshot(TARGET)

    if expected != snapshot(SOURCE):
        raise RuntimeError("source_changed_during_test")

    if expected != actual:
        raise RuntimeError("restored_table_contents_mismatch")

    print(json.dumps({
        "event": "restore.roundtrip_passed",
        "tables_compared": len(actual),
        "source": SOURCE,
        "target": TARGET,
        "released": False,
    }))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        reason = (
            str(exc)
            if isinstance(exc, RuntimeError)
            else type(exc).__name__
        )
        print(json.dumps({
            "event": "restore.roundtrip_failed",
            "reason": reason,
        }))
        sys.exit(1)