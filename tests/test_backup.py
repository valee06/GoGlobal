from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from backup.backup import (
    BackupError,
    Settings,
    cleanup_expired,
    ensure_storage,
    parse_schedule,
    run_backup,
    seconds_until_next_run,
    should_run_today,
    valid_manifest,
)

UTC = timezone.utc


class FakeRunner:
    """Подменяет PostgreSQL и GPG для тестов без реальной БД."""

    def __init__(self, fail_on: str | None = None):
        self.fail_on = fail_on
        self.calls: list[list[str]] = []

    def __call__(
        self,
        command,
        *,
        check,
        stdout,
        stderr,
        env=None,
        input=None,
    ):
        command = list(command)
        self.calls.append(command)
        executable = Path(command[0]).name

        if self.fail_on == executable:
            raise subprocess.CalledProcessError(
                2,
                command,
                stderr=b"sensitive output must not be logged",
            )

        if executable == "pg_dump":
            target = Path(command[command.index("--file") + 1])
            target.write_bytes(b"fake-postgres-custom-archive")
            return subprocess.CompletedProcess(command, 0, b"", b"")

        if executable == "pg_dumpall":
            return subprocess.CompletedProcess(
                command,
                0,
                b"-- PostgreSQL cluster globals\nCREATE ROLE backup_role;\n",
                b"",
            )

        if executable == "gpg":
            output = Path(command[command.index("--output") + 1])
            source = Path(command[-1])

            # Только тестовая подмена: настоящее шифрование выполняет GPG.
            output.write_bytes(source.read_bytes())
            return subprocess.CompletedProcess(command, 0, b"", b"")

        if executable == "pg_restore":
            return subprocess.CompletedProcess(command, 0, b"", b"")

        raise AssertionError(f"Unexpected executable: {executable}")


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.backups = self.root / "backups"

        self.settings = Settings(
            backup_dir=self.backups,
            database="goglobal_test",
            pg_env={
                "PGHOST": "postgres",
                "PGDATABASE": "goglobal_test",
                "PGUSER": "backup",
                "PGPASSWORD": "not-logged",
            },
            encryption_passphrase="a-very-long-test-passphrase-value",
        )

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def file_hash(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def add_bundle(
        self,
        backup_id: str,
        created_at: datetime,
        content: bytes = b"recent-valid-dump",
    ) -> Path:
        self.backups.mkdir(mode=0o700, parents=True, exist_ok=True)

        dump_name = f"{backup_id}.dump.gpg"
        globals_name = f"{backup_id}.globals.sql.gpg"

        dump = self.backups / dump_name
        globals_file = self.backups / globals_name
        dump.write_bytes(content)
        globals_file.write_bytes(b"roles")

        manifest = {
            "schema_version": 1,
            "created_at": created_at.isoformat().replace("+00:00", "Z"),
            "database_dump": dump_name,
            "database_dump_size": dump.stat().st_size,
            "database_dump_sha256": self.file_hash(dump),
            "globals_dump": globals_name,
            "globals_dump_size": globals_file.stat().st_size,
            "globals_dump_sha256": self.file_hash(globals_file),
        }

        manifest_path = self.backups / f"{backup_id}.manifest.json"
        manifest_path.write_text(
            json.dumps(manifest),
            encoding="utf-8",
        )
        return manifest_path

    def test_success_creates_encrypted_bundle_manifest_and_log(self):
        now = datetime(2026, 11, 29, 3, 0, tzinfo=UTC)
        runner = FakeRunner()

        result = run_backup(
            self.settings,
            now=now,
            runner=runner,
            notifier=lambda *_: True,
        )

        self.assertTrue(result)

        manifests = list(self.backups.glob("goglobal_*.manifest.json"))
        self.assertEqual(len(manifests), 1)

        manifest, valid = valid_manifest(manifests[0])
        self.assertTrue(valid)
        self.assertEqual(manifest["database"], "goglobal_test")
        self.assertEqual(manifest["encryption"], "GPG symmetric AES256")
        self.assertEqual(
            manifest["validation"]["pg_restore_full_read"],
            "passed",
        )

        self.assertEqual(
            len(list(self.backups.glob("*.dump.gpg"))),
            1,
        )
        self.assertEqual(
            len(list(self.backups.glob("*.globals.sql.gpg"))),
            1,
        )

        log_path = self.backups / "logs" / "backup.jsonl"
        self.assertEqual(log_path.stat().st_mode & 0o777, 0o600)

        log_text = log_path.read_text(encoding="utf-8")
        self.assertIn('"result": "succeeded"', log_text)
        self.assertNotIn("not-logged", log_text)
        self.assertNotIn(
            self.settings.encryption_passphrase,
            log_text,
        )

        executables = [Path(call[0]).name for call in runner.calls]
        self.assertEqual(executables.count("pg_dumpall"), 1)
        self.assertIn("pg_dump", executables)
        self.assertIn("pg_restore", executables)

    def test_failure_does_not_delete_last_good_copy_inside_retention(self):
        now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
        manifest_path = self.add_bundle(
            "goglobal_recent",
            now - timedelta(days=2),
        )

        runner = FakeRunner(fail_on="pg_dump")
        alerts = []

        def notifier(*args):
            alerts.append(args)
            return True

        result = run_backup(
            self.settings,
            now=now,
            runner=runner,
            notifier=notifier,
        )

        self.assertFalse(result)
        self.assertTrue(manifest_path.exists())

        manifest, valid = valid_manifest(manifest_path)
        self.assertTrue(valid)
        self.assertTrue(
            (self.backups / manifest["database_dump"]).exists()
        )
        self.assertTrue(
            (self.backups / manifest["globals_dump"]).exists()
        )
        self.assertEqual(len(alerts), 1)

        log_text = (
            self.backups / "logs" / "backup.jsonl"
        ).read_text(encoding="utf-8")

        self.assertIn('"result": "failed"', log_text)
        self.assertNotIn("sensitive output", log_text)

    def test_retention_deletes_expired_bundles_but_keeps_recent(self):
        now = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)

        old = self.add_bundle(
            "goglobal_old",
            now - timedelta(days=8),
        )
        recent = self.add_bundle(
            "goglobal_recent",
            now - timedelta(days=6),
        )

        removed = cleanup_expired(self.settings, now=now)

        self.assertEqual(removed, 1)

        self.assertFalse(old.exists())
        self.assertFalse(
            (self.backups / "goglobal_old.dump.gpg").exists()
        )
        self.assertFalse(
            (self.backups / "goglobal_old.globals.sql.gpg").exists()
        )

        self.assertTrue(recent.exists())
        _, valid = valid_manifest(recent)
        self.assertTrue(valid)

    def test_backup_directory_cannot_be_inside_pgdata(self):
        pgdata = self.root / "postgres-data"

        settings = Settings(
            backup_dir=pgdata / "backup",
            database="db",
            pg_env=self.settings.pg_env,
            encryption_passphrase=self.settings.encryption_passphrase,
        )

        with patch.dict(os.environ, {"PGDATA": str(pgdata)}):
            with self.assertRaises(BackupError):
                ensure_storage(settings)

    def test_schedule_catches_up_after_missed_daily_run(self):
        now = datetime(2026, 11, 29, 4, 0, tzinfo=UTC)
        target = datetime(2026, 11, 29, 3, 0, tzinfo=UTC)
        schedule = parse_schedule("03:00")

        self.assertTrue(
            should_run_today(now, schedule, None)
        )
        self.assertFalse(
            should_run_today(
                now,
                schedule,
                target + timedelta(minutes=2),
            )
        )
        self.assertEqual(
            seconds_until_next_run(now, schedule),
            23 * 3600,
        )

    def test_schedule_rejects_invalid_time(self):
        with self.assertRaises(ValueError):
            parse_schedule("25:90")


if __name__ == "__main__":
    unittest.main()