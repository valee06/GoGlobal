import hashlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

from test_restore_roundtrip import SOURCE, snapshot


COMPOSE = [
    "docker", "compose",
    "--env-file", ".env.backup",
    "--env-file", ".env.restore",
    "-f", "docker-compose.restore.yml",
]


def file_hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def expect_rejection(directory, manifest_name, reason, extra=None):
    command = COMPOSE + [
        "run", "--rm", "--no-deps",
        "-v", f"{directory}:/backups:ro",
    ]
    command += extra or []
    command += ["restore", manifest_name]

    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=600,
    )

    events = []
    for line in result.stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            events.append(event)

    matched = any(
        event.get("event") == "restore.failed"
        and event.get("reason") == reason
        for event in events
    )

    if result.returncode != 1 or not matched:
        # Не печатаем полный вывод команд или содержимое копии.
        observed = [
            event.get("reason")
            for event in events
            if event.get("event") == "restore.failed"
        ]
        raise RuntimeError(
            f"Unexpected result: expected={reason}, "
            f"exit={result.returncode}, observed={observed}"
        )

    print(f"PASS: {reason}")


def main():
    root = Path.home() / "goglobal-backups"
    manifests = list(root.glob("*.manifest.json"))
    if not manifests:
        raise RuntimeError("No backup manifests found")

    source_manifest = max(manifests, key=lambda path: path.stat().st_mtime)
    data = json.loads(source_manifest.read_text())

    names = [
        source_manifest.name,
        data["database_dump"],
        data["globals_dump"],
    ]
    for name in names:
        if Path(name).name != name:
            raise RuntimeError("Invalid artifact name")

    original_hashes = {
        name: file_hash(root / name)
        for name in names
    }
    database_before = snapshot(SOURCE)

    # Временные копии лежат в уже доступном Docker каталоге.
    # Оригинальные файлы не изменяются.
    with tempfile.TemporaryDirectory(
        prefix=".d07-rejection-test-",
        dir=root,
    ) as directory:
        temporary = Path(directory)

        for name in names:
            shutil.copyfile(root / name, temporary / name)

        dump = temporary / data["database_dump"]

        # 1. Повреждение шифрованного дампа.
        with dump.open("r+b") as stream:
            byte = stream.read(1)
            if not byte:
                raise RuntimeError("Empty backup")
            stream.seek(0)
            stream.write(bytes([byte[0] ^ 1]))

        expect_rejection(
            temporary,
            source_manifest.name,
            "artifact_hash_mismatch",
        )

        # Возвращаем корректную тестовую копию.
        shutil.copyfile(root / data["database_dump"], dump)

        # 2. Заведомо неверный ключ только для этого контейнера.
        expect_rejection(
            temporary,
            source_manifest.name,
            "utility_failed_gpg",
            extra=[
                "-e",
                "BACKUP_ENCRYPTION_PASSPHRASE=d07-intentionally-wrong-key",
            ],
        )

        # 3. Корректная копия, но целевая БД уже заполнена.
        expect_rejection(
            temporary,
            source_manifest.name,
            "target_not_empty",
        )

    if snapshot(SOURCE) != database_before:
        raise RuntimeError("Restore database changed during rejection tests")

    for name, expected in original_hashes.items():
        if file_hash(root / name) != expected:
            raise RuntimeError("Original backup changed")

    print(json.dumps({
        "event": "restore.rejection_tests_passed",
        "tests": 3,
        "database_unchanged": True,
        "original_backups_unchanged": True,
        "released": False,
    }))


if __name__ == "__main__":
    main()