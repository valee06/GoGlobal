#!/usr/bin/env python3
"""Daily, encrypted PostgreSQL backup runner for GoGlobal (D06-3).

The runner writes database and cluster-role dumps to a dedicated mounted
volume, validates the encrypted artifacts by decrypting them and reading the
whole custom archive, publishes them atomically with a manifest, and applies
7-day retention. It never logs credentials or command output.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import smtplib
import ssl
from email.message import EmailMessage
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Callable, Mapping, Sequence
from urllib.parse import urlparse

UTC = timezone.utc
BACKUP_PREFIX = "goglobal_"
MANIFEST_SUFFIX = ".manifest.json"


class BackupError(RuntimeError):
    """A safe-to-report backup failure (without command output or secrets)."""


@dataclass(frozen=True)
class Settings:
    backup_dir: Path
    database: str
    pg_env: Mapping[str, str]
    encryption_passphrase: str
    retention_days: int = 7
    schedule_utc: str = "03:00"
    retry_minutes: int = 60
    alert_webhook_url: str | None = None

    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_to: str = "goglobal.care@yandex.ru"
    smtp_use_tls: bool = True
    smtp_use_ssl: bool = False

    @classmethod
    def from_env(cls) -> "Settings":
        required = (
            "PGHOST", "PGDATABASE", "PGUSER", "PGPASSWORD",
            "BACKUP_ENCRYPTION_PASSPHRASE",
        )
        missing = [name for name in required if not os.environ.get(name)]
        if missing:
            raise BackupError("missing_required_environment")

        try:
            smtp_port = int(os.getenv("BACKUP_SMTP_PORT", "587"))
            smtp_tls = os.getenv("BACKUP_SMTP_USE_TLS", "1").lower() in ("1", "true", "yes")
            smtp_ssl = os.getenv("BACKUP_SMTP_USE_SSL", "0").lower() in ("1", "true", "yes")
            if not 1 <= smtp_port <= 65535 or (smtp_tls and smtp_ssl):
                raise ValueError("invalid SMTP configuration")
            retention = int(os.getenv("BACKUP_RETENTION_DAYS", "7"))
            retry = int(os.getenv("BACKUP_RETRY_MINUTES", "60"))
            parse_schedule(os.getenv("BACKUP_SCHEDULE_UTC", "03:00"))
        except (TypeError, ValueError) as exc:
            raise BackupError("invalid_backup_configuration") from exc
        if not 1 <= retention <= 7 or not 1 <= retry <= 1440:
            raise BackupError("invalid_backup_configuration")

        pg_names = ("PGHOST", "PGPORT", "PGDATABASE", "PGUSER", "PGPASSWORD", "PGSSLMODE", "PGSSLROOTCERT")
        pg_env = {name: os.environ[name] for name in pg_names if os.environ.get(name) is not None}
        return cls(
            backup_dir=Path(os.getenv("BACKUP_DIR", "/backups")).expanduser(),
            database=os.environ["PGDATABASE"],
            pg_env=pg_env,
            encryption_passphrase=os.environ["BACKUP_ENCRYPTION_PASSPHRASE"],
            retention_days=retention,
            schedule_utc=os.getenv("BACKUP_SCHEDULE_UTC", "03:00"),
            retry_minutes=retry,
            alert_webhook_url=os.getenv("BACKUP_ALERT_WEBHOOK_URL") or None,
            smtp_host=os.getenv("BACKUP_SMTP_HOST", ""),
            smtp_port=smtp_port,
            smtp_user=os.getenv("BACKUP_SMTP_USER", ""),
            smtp_password=os.getenv("BACKUP_SMTP_PASSWORD", ""),
            smtp_from=os.getenv("BACKUP_SMTP_FROM", ""),
            smtp_to=os.getenv("BACKUP_SMTP_TO", "goglobal.care@yandex.ru"),
            smtp_use_tls=smtp_tls,
            smtp_use_ssl=smtp_ssl,
        )


def utc_now() -> datetime:
    return datetime.now(UTC)


def iso_utc(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def parse_schedule(value: str) -> dt_time:
    match = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)", value or "")
    if not match:
        raise ValueError("schedule must have HH:MM format")
    return dt_time(hour=int(match.group(1)), minute=int(match.group(2)), tzinfo=UTC)


def should_run_today(now: datetime, scheduled: dt_time, last_success: datetime | None) -> bool:
    now = now.astimezone(UTC)
    target = datetime.combine(now.date(), scheduled).astimezone(UTC)
    return now >= target and (last_success is None or last_success.astimezone(UTC) < target)


def seconds_until_next_run(now: datetime, scheduled: dt_time) -> int:
    now = now.astimezone(UTC)
    target = datetime.combine(now.date(), scheduled).astimezone(UTC)
    if target <= now:
        target += timedelta(days=1)
    return max(1, int((target - now).total_seconds()))


def _safe_mkdir(path: Path, mode: int = 0o700) -> None:
    try:
        path.mkdir(parents=True, exist_ok=True, mode=mode)
        path.chmod(mode)
    except OSError as exc:
        raise BackupError("backup_storage_permissions_failed") from exc


def ensure_storage(settings: Settings) -> None:
    if not settings.backup_dir.is_absolute():
        raise BackupError("backup_directory_must_be_absolute")
    backup_dir = settings.backup_dir.resolve()
    pgdata = Path(os.getenv("PGDATA", "/var/lib/postgresql/data")).resolve()
    if backup_dir == pgdata or pgdata in backup_dir.parents:
        raise BackupError("backup_directory_inside_database_data_directory")
    _safe_mkdir(backup_dir, 0o700)
    logs_dir = backup_dir / "logs"
    _safe_mkdir(logs_dir, 0o700)
    if not os.access(backup_dir, os.W_OK | os.X_OK):
        raise BackupError("backup_storage_not_writable")


def _write_json_line(settings: Settings, payload: Mapping[str, object]) -> None:
    logs_dir = settings.backup_dir / "logs"
    try:
        _safe_mkdir(logs_dir, 0o700)
        path = logs_dir / "backup.jsonl"
        data = (json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        # Keep a safe event on stdout if the dedicated log volume is unavailable.
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True), file=sys.stderr, flush=True)


def log_event(
    settings: Settings,
    event_id: str,
    result: str,
    *,
    event: str,
    reason_code: str | None = None,
    error_type: str | None = None,
    backup_id: str | None = None,
) -> None:
    entry: dict[str, object] = {
        "timestamp": iso_utc(utc_now()),
        "event_id": event_id,
        "event": event,
        "operation": "backup.create",
        "object_type": "database",
        "object": settings.database,
        "actor_id": None,
        "result": result,
    }
    if reason_code:
        entry["reason_code"] = reason_code
    if error_type:
        entry["error_type"] = error_type
    if backup_id:
        entry["backup_id"] = backup_id
    _write_json_line(settings, entry)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file_obj:
        for chunk in iter(lambda: file_obj.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fsync_file(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def run_command(
    command: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    input_data: bytes | None = None,
    runner: Callable = subprocess.run,
) -> None:
    try:
        runner(
            list(command),
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=dict(env) if env is not None else None,
            input=input_data,
        )
    except FileNotFoundError as exc:
        raise BackupError("required_backup_utility_missing") from exc
    except subprocess.CalledProcessError as exc:
        # Never persist stderr: PostgreSQL/GPG errors can contain sensitive values.
        raise BackupError(f"backup_command_failed_{exc.returncode}") from exc


def encrypt_file(source: Path, destination: Path, settings: Settings, stage: Path, runner: Callable) -> None:
    command = [
        "gpg", "--no-options", "--homedir", str(stage / "gnupg"), "--batch", "--yes", "--no-symkey-cache",
        "--pinentry-mode", "loopback", "--passphrase-fd", "0",
        "--symmetric", "--cipher-algo", "AES256",
        "--output", str(destination), str(source),
    ]
    run_command(command, input_data=settings.encryption_passphrase.encode("utf-8"), runner=runner)
    if not destination.is_file() or destination.stat().st_size == 0:
        raise BackupError("encrypted_backup_artifact_empty")
    destination.chmod(0o600)
    fsync_file(destination)


def decrypt_file(source: Path, destination: Path, settings: Settings, stage: Path, runner: Callable) -> None:
    command = [
        "gpg", "--no-options", "--homedir", str(stage / "gnupg"), "--batch", "--yes", "--no-symkey-cache",
        "--pinentry-mode", "loopback", "--passphrase-fd", "0",
        "--decrypt", "--output", str(destination), str(source),
    ]
    run_command(command, input_data=settings.encryption_passphrase.encode("utf-8"), runner=runner)
    if not destination.is_file() or destination.stat().st_size == 0:
        raise BackupError("decrypted_backup_artifact_empty")
    destination.chmod(0o600)


def capture_command(
    command: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    runner: Callable = subprocess.run,
) -> bytes:
    try:
        result = runner(
            list(command), check=True, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=dict(env) if env is not None else None,
        )
        return result.stdout or b""
    except FileNotFoundError as exc:
        raise BackupError("required_backup_utility_missing") from exc
    except subprocess.CalledProcessError as exc:
        raise BackupError(f"backup_command_failed_{exc.returncode}") from exc


def validate_dump(path: Path, runner: Callable = subprocess.run) -> None:
    # --list validates the archive directory; writing the whole archive to
    # /dev/null forces pg_restore to read/decompress all data blocks as well.
    run_command(["pg_restore", "--list", str(path)], runner=runner)
    run_command(["pg_restore", "--file", os.devnull, str(path)], runner=runner)


def valid_manifest(path: Path) -> tuple[dict, bool]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        dump_name = data["database_dump"]
        globals_name = data["globals_dump"]
        if Path(dump_name).name != dump_name or Path(globals_name).name != globals_name:
            return data, False
        dump_path = path.parent / dump_name
        globals_path = path.parent / globals_name
        valid = (
            data.get("schema_version") == 1
            and dump_path.is_file()
            and globals_path.is_file()
            and dump_path.stat().st_size == int(data["database_dump_size"])
            and globals_path.stat().st_size == int(data["globals_dump_size"])
            and sha256_file(dump_path) == data["database_dump_sha256"]
            and sha256_file(globals_path) == data["globals_dump_sha256"]
        )
        return data, bool(valid)
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return {}, False


def latest_successful_backup(settings: Settings) -> datetime | None:
    latest: datetime | None = None
    if not settings.backup_dir.exists():
        return None
    for path in settings.backup_dir.glob(f"{BACKUP_PREFIX}*{MANIFEST_SUFFIX}"):
        data, valid = valid_manifest(path)
        if not valid:
            continue
        try:
            created = parse_timestamp(str(data["created_at"]))
        except (KeyError, ValueError, TypeError):
            continue
        if latest is None or created > latest:
            latest = created
    return latest


def cleanup_expired(settings: Settings, now: datetime | None = None) -> int:
    """Delete only backup bundles older than retention; recent valid copies stay.

    This function is safe to run after a failed backup too. It cannot remove a
    backup inside the configured retention window, including the latest usable
    copy. Incomplete staging directories are deliberately not treated as backups.
    """
    if not settings.backup_dir.exists():
        return 0
    now = (now or utc_now()).astimezone(UTC)
    cutoff = now - timedelta(days=settings.retention_days)
    removed = 0
    for manifest_path in settings.backup_dir.glob(f"{BACKUP_PREFIX}*{MANIFEST_SUFFIX}"):
        data, _ = valid_manifest(manifest_path)
        try:
            created = parse_timestamp(str(data.get("created_at", "")))
        except (ValueError, TypeError):
            created = datetime.fromtimestamp(manifest_path.stat().st_mtime, UTC)
        if created < cutoff:
            for key in ("database_dump", "globals_dump"):
                name = data.get(key)
                if isinstance(name, str) and Path(name).name == name:
                    target = settings.backup_dir / name
                    with contextlib.suppress(FileNotFoundError):
                        target.unlink()
            with contextlib.suppress(FileNotFoundError):
                manifest_path.unlink()
            removed += 1

    # Remove orphaned recognized artifacts only after the same 7-day window.
    manifest_names = {
        str(item.get(key))
        for manifest in settings.backup_dir.glob(f"{BACKUP_PREFIX}*{MANIFEST_SUFFIX}")
        for item, _ in [valid_manifest(manifest)]
        for key in ("database_dump", "globals_dump")
        if isinstance(item.get(key), str)
    }
    for artifact in settings.backup_dir.glob(f"{BACKUP_PREFIX}*"):
        if artifact.is_file() and not artifact.name.endswith(MANIFEST_SUFFIX) and artifact.name not in manifest_names:
            if datetime.fromtimestamp(artifact.stat().st_mtime, UTC) < cutoff:
                with contextlib.suppress(FileNotFoundError):
                    artifact.unlink()
    return removed


def notify_smtp(settings: Settings, event_id: str, reason_code: str) -> bool:
    """Send a minimal alert without database contents or subprocess output."""
    try:
        if not settings.smtp_from or not settings.smtp_to:
            return False
        # Never authenticate or transmit operational alerts over plaintext SMTP.
        if not (settings.smtp_use_tls or settings.smtp_use_ssl):
            return False
        if settings.smtp_use_tls and settings.smtp_use_ssl:
            return False
        message = EmailMessage()
        message["Subject"] = "[GoGlobal] Ошибка резервного копирования"
        message["From"] = settings.smtp_from
        message["To"] = settings.smtp_to
        message.set_content(
            "Не удалось создать резервную копию GoGlobal.\n"
            f"Время UTC: {iso_utc(utc_now())}\n"
            f"ID события: {event_id}\n"
            f"Код ошибки: {reason_code}\n"
            "Проверьте служебный журнал резервирования.\n"
        )
        context = ssl.create_default_context()
        if settings.smtp_use_ssl:
            client = smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port,
                                      timeout=15, context=context)
        else:
            client = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15)
        with client as smtp:
            if settings.smtp_use_tls:
                smtp.ehlo()
                smtp.starttls(context=context)
                smtp.ehlo()
            if settings.smtp_user:
                smtp.login(settings.smtp_user, settings.smtp_password)
            refused = smtp.send_message(message)
            return not refused
    except (smtplib.SMTPException, OSError, ValueError):
        return False


def notify_team(settings: Settings, event_id: str, reason_code: str) -> bool:
    """Use SMTP when configured, otherwise the existing optional webhook."""
    if settings.smtp_host:
        return notify_smtp(settings, event_id, reason_code)
    if not settings.alert_webhook_url:
        return False
    payload = {
        "event": "goglobal.backup.failed",
        "event_id": event_id,
        "timestamp": iso_utc(utc_now()),
        "database": settings.database,
        "result": "failed",
        "reason_code": reason_code,
    }
    request = urllib.request.Request(
        settings.alert_webhook_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return 200 <= response.status < 300
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False


@contextlib.contextmanager
def backup_lock(settings: Settings):
    lock_path = settings.backup_dir / ".backup.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BackupError("backup_already_running") from exc
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def run_backup(
    settings: Settings,
    *,
    now: datetime | None = None,
    runner: Callable = subprocess.run,
    notifier: Callable[[Settings, str, str], bool] = notify_team,
) -> bool:
    event_id = str(uuid.uuid4())
    backup_id = f"{BACKUP_PREFIX}{(now or utc_now()).astimezone(UTC).strftime('%Y%m%dT%H%M%SZ')}_{event_id[:8]}"
    stage: Path | None = None
    published: list[Path] = []
    storage_ready = False
    log_event(settings, event_id, "started", event="backup.started", backup_id=backup_id)
    try:
        ensure_storage(settings)
        storage_ready = True
        with backup_lock(settings):
            stage = Path(tempfile.mkdtemp(prefix=".staging-", dir=settings.backup_dir))
            stage.chmod(0o700)
            gnupg_home = stage / "gnupg"
            _safe_mkdir(gnupg_home, 0o700)

            plain_dump = stage / "database.dump"
            plain_globals = stage / "globals.sql"
            encrypted_dump = stage / "database.dump.gpg"
            encrypted_globals = stage / "globals.sql.gpg"

            pg_env = dict(settings.pg_env)
            pg_env["PGCONNECT_TIMEOUT"] = pg_env.get("PGCONNECT_TIMEOUT", "10")
            run_command(
                ["pg_dump", "--no-password", "--format=custom", "--file", str(plain_dump)],
                env=pg_env,
                runner=runner,
            )
            if not plain_dump.is_file() or plain_dump.stat().st_size == 0:
                raise BackupError("database_dump_empty")
            plain_dump.chmod(0o600)
            fsync_file(plain_dump)

            # pg_dumpall --globals-only captures cluster roles and grants,
            # which pg_dump of a single database does not include.
            globals_bytes = capture_command(
                ["pg_dumpall", "--no-password", "--globals-only"],
                env=pg_env,
                runner=runner,
            )
            if not globals_bytes.strip():
                raise BackupError("globals_dump_empty")
            with plain_globals.open("wb") as stream:
                stream.write(globals_bytes)
                stream.flush()
                os.fsync(stream.fileno())
            plain_globals.chmod(0o600)

            encrypt_file(plain_dump, encrypted_dump, settings, stage, runner)
            encrypt_file(plain_globals, encrypted_globals, settings, stage, runner)

            # Validate the encrypted copies, not just their plaintext sources.
            restored_dump = stage / "verify.dump"
            restored_globals = stage / "verify.globals.sql"
            decrypt_file(encrypted_dump, restored_dump, settings, stage, runner)
            decrypt_file(encrypted_globals, restored_globals, settings, stage, runner)
            validate_dump(restored_dump, runner)
            if not restored_globals.read_bytes().strip():
                raise BackupError("globals_dump_validation_failed")

            created_at = iso_utc(now or utc_now())
            final_dump_name = f"{backup_id}.dump.gpg"
            final_globals_name = f"{backup_id}.globals.sql.gpg"
            final_manifest_name = f"{backup_id}{MANIFEST_SUFFIX}"
            final_dump = settings.backup_dir / final_dump_name
            final_globals = settings.backup_dir / final_globals_name
            final_manifest = settings.backup_dir / final_manifest_name

            manifest = {
                "schema_version": 1,
                "backup_id": backup_id,
                "created_at": created_at,
                "database": settings.database,
                "format": "pg_dump custom + pg_dumpall globals-only",
                "encryption": "GPG symmetric AES256",
                "validation": {
                    "gpg_decrypt": "passed",
                    "pg_restore_list": "passed",
                    "pg_restore_full_read": "passed",
                    "globals_dump_non_empty": "passed",
                },
                "retention_days": settings.retention_days,
                "database_dump": final_dump_name,
                "database_dump_size": encrypted_dump.stat().st_size,
                "database_dump_sha256": sha256_file(encrypted_dump),
                "globals_dump": final_globals_name,
                "globals_dump_size": encrypted_globals.stat().st_size,
                "globals_dump_sha256": sha256_file(encrypted_globals),
            }
            manifest_stage = stage / "manifest.json"
            with manifest_stage.open("w", encoding="utf-8") as stream:
                json.dump(manifest, stream, ensure_ascii=False, sort_keys=True, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            manifest_stage.chmod(0o600)

            # Files appear as a usable bundle only after the manifest is moved.
            os.replace(encrypted_dump, final_dump)
            published.append(final_dump)
            os.replace(encrypted_globals, final_globals)
            published.append(final_globals)
            os.replace(manifest_stage, final_manifest)
            published.append(final_manifest)
            for item in published:
                item.chmod(0o600)
            fsync_directory(settings.backup_dir)

        log_event(settings, event_id, "succeeded", event="backup.succeeded", backup_id=backup_id)
        return True
    except Exception as exc:
        # Roll back only artifacts from this run. Older successful bundles are untouched.
        for item in published:
            with contextlib.suppress(OSError):
                item.unlink()
        reason_code = str(exc) if isinstance(exc, BackupError) else "unexpected_backup_error"
        if not re.fullmatch(r"[a-z0-9_]+", reason_code):
            reason_code = "unexpected_backup_error"
        log_event(
            settings,
            event_id,
            "failed",
            event="backup.failed",
            reason_code=reason_code,
            error_type=type(exc).__name__,
            backup_id=backup_id,
        )
        try:
            notified = notifier(settings, event_id, reason_code)
            if notified:
                log_event(settings, event_id, "succeeded", event="backup.alert_succeeded", backup_id=backup_id)
            else:
                log_event(settings, event_id, "warning", event="backup.alert_failed", reason_code="team_notification_failed", backup_id=backup_id)
        except Exception:
            log_event(settings, event_id, "warning", event="backup.alert_failed", reason_code="team_notification_failed", backup_id=backup_id)
        return False
    finally:
        if stage is not None:
            shutil.rmtree(stage, ignore_errors=True)
        if storage_ready:
            # Retention runs on failure too, but only artifacts older than the
            # configured window are eligible; recent usable copies remain.
            try:
                cleanup_expired(settings, now=now)
            except OSError:
                log_event(settings, event_id, "warning", event="backup.retention_warning", reason_code="retention_cleanup_failed", backup_id=backup_id)


def run_schedule(settings: Settings) -> None:
    scheduled = parse_schedule(settings.schedule_utc)
    print(f"GoGlobal backup scheduler active (UTC {settings.schedule_utc})", flush=True)
    while True:
        try:
            ensure_storage(settings)
        except (BackupError, OSError):
            event_id = str(uuid.uuid4())
            reason_code = "backup_storage_unavailable"
            log_event(settings, event_id, "failed", event="backup.storage_unavailable", reason_code=reason_code)
            if not notify_team(settings, event_id, reason_code):
                log_event(settings, event_id, "warning", event="backup.alert_failed", reason_code="team_notification_failed")
            time.sleep(settings.retry_minutes * 60)
            continue
        now = utc_now()
        last_success = latest_successful_backup(settings)
        if should_run_today(now, scheduled, last_success):
            if not run_backup(settings):
                time.sleep(settings.retry_minutes * 60)
            continue
        time.sleep(min(seconds_until_next_run(now, scheduled), 3600))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GoGlobal encrypted PostgreSQL daily backup")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--run-once", action="store_true", help="create one backup and exit")
    mode.add_argument("--schedule", action="store_true", help="run daily scheduler (UTC)")
    args = parser.parse_args(argv)
    try:
        settings = Settings.from_env()
        if args.run_once:
            return 0 if run_backup(settings) else 1
        run_schedule(settings)
    except BackupError as exc:
        # Safe reason code only; never print environment variables or subprocess output.
        print(f"backup initialization failed: {exc}", file=sys.stderr, flush=True)
        return 1
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
