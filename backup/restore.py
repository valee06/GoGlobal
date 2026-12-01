"""Technical restore into an empty, isolated PostgreSQL 17 database."""
import argparse
import hashlib
import json
import os
import re
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def run(args, *, secret=None):
    result = subprocess.run(
        args,
        input=secret,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=600,
    )
    require(
        result.returncode == 0,
        "utility_failed_" + Path(args[0]).name,
    )
    return result.stdout.decode("utf-8")


def sql(query):
    return run([
        "psql", "-X", "--no-password",
        "-v", "ON_ERROR_STOP=1",
        "-At", "-c", query,
    ]).strip()


def artifact(root, name, size, digest):
    require(
        isinstance(name, str) and Path(name).name == name,
        "invalid_artifact_name",
    )
    path = root / name
    require(
        path.is_file() and not path.is_symlink(),
        "artifact_missing",
    )
    require(
        path.stat().st_size == int(size) and int(size) > 0,
        "artifact_size_mismatch",
    )

    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(block)

    require(checksum.hexdigest() == digest, "artifact_hash_mismatch")
    return path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "manifest",
        help="Exact manifest filename under /backups",
    )
    args = parser.parse_args()

    require(
        os.getenv("PGHOST") == "db-restore"
        and os.getenv("PGDATABASE") == "goglobal_restore"
        and os.getenv("PGUSER") == "restore_operator",
        "wrong_restore_target",
    )
    require(bool(os.getenv("PGPASSWORD")), "missing_database_password")

    secret = os.environ.get("BACKUP_ENCRYPTION_PASSPHRASE", "")
    require(
        bool(secret) and "\n" not in secret and "\r" not in secret,
        "missing_or_invalid_passphrase",
    )
    require(
        Path(args.manifest).name == args.manifest
        and args.manifest.endswith(".manifest.json"),
        "invalid_manifest_name",
    )

    root = Path("/backups")
    manifest_path = root / args.manifest
    require(
        not manifest_path.is_symlink() and manifest_path.is_file(),
        "manifest_missing",
    )
    data = json.loads(manifest_path.read_text())

    require(
        data.get("schema_version") == 1,
        "unsupported_manifest_version",
    )
    require(
        data.get("database") == "goglobal",
        "unexpected_source_database",
    )

    created = datetime.fromisoformat(
        data["created_at"].replace("Z", "+00:00")
    )
    require(created.tzinfo is not None, "invalid_timestamp")

    age = datetime.now(timezone.utc) - created
    require(
        timedelta(0) <= age <= timedelta(days=7),
        "backup_outside_retention",
    )

    artifacts = {}
    for key in ("database_dump", "globals_dump"):
        artifacts[key] = artifact(
            root,
            data[key],
            data[key + "_size"],
            data[key + "_sha256"],
        )

    with tempfile.TemporaryDirectory(prefix="restore-") as temp:
        stage = Path(temp)
        home = stage / "gnupg"
        home.mkdir(mode=0o700)

        for key, source in artifacts.items():
            run([
                "gpg",
                "--no-options",
                "--homedir", str(home),
                "--batch",
                "--no-symkey-cache",
                "--pinentry-mode", "loopback",
                "--passphrase-fd", "0",
                "--output", str(stage / key),
                "--decrypt", str(source),
            ], secret=secret.encode())

            require(
                (stage / key).stat().st_size > 0,
                "empty_decrypted_artifact",
            )

        dump = str(stage / "database_dump")
        listing = run(["pg_restore", "--list", dump])

        require(
            re.search(
                r"Dumped from database version: 17(?:\.|\s)",
                listing,
            ) is not None,
            "unsupported_source_postgres_version",
        )

        required_tables = (
            "accounts_user",
            "django_migrations",
            "exchange_personaltask",
            "exchange_exchangeparticipation",
            "exchange_buddyassignment",
        )
        for table in required_tables:
            require(
                re.search(
                    r" TABLE public " + table + r"\s",
                    listing,
                ) is not None,
                "incompatible_schema_" + table,
            )

        # Полное чтение архива до изменения целевой БД.
        run(["pg_restore", "--file", os.devnull, dump])

        require(
            sql("SHOW server_version_num").startswith("17"),
            "unsupported_target_postgres_version",
        )
        require(
            sql(
                "SELECT count(*) FROM pg_namespace "
                "WHERE nspname NOT LIKE 'pg_%' "
                "AND nspname NOT IN ('public', 'information_schema')"
            ) == "0",
            "target_contains_extra_schemas",
        )
        require(
            sql(
                "SELECT count(*) FROM pg_class c "
                "JOIN pg_namespace n ON n.oid=c.relnamespace "
                "WHERE n.nspname='public' "
                "AND c.relkind IN ('r','p','v','m','S','f')"
            ) == "0",
            "target_not_empty",
        )

        # В учебном стенде владельцем будет restore_operator.
        # Кластерные роли, пароли и исходные права не применяются.
        run([
            "pg_restore",
            "--no-password",
            "--exit-on-error",
            "--single-transaction",
            "--no-owner",
            "--no-privileges",
            "--no-tablespaces",
            "--dbname", "goglobal_restore",
            dump,
        ])

    print(json.dumps({
        "event": "restore.technical_succeeded",
        "manifest": args.manifest,
        "users": int(sql("SELECT count(*) FROM accounts_user")),
        "tasks": int(sql("SELECT count(*) FROM exchange_personaltask")),
        "released": False,
    }, ensure_ascii=False))


if __name__ == "__main__":
    os.umask(0o077)
    try:
        main()
    except Exception as exc:
        reason = (
            str(exc) if isinstance(exc, ValueError)
            else type(exc).__name__
        )
        if not re.fullmatch(r"[a-zA-Z0-9_]+", reason):
            reason = "invalid_backup_or_configuration"

        print(json.dumps({
            "event": "restore.failed",
            "reason": reason,
            "released": False,
        }))
        raise SystemExit(1)