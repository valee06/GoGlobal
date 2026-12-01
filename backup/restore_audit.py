"""Durable, secret-free journal for the isolated restore command."""
import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path


def append_event(directory, payload):
    path = Path(directory) / "restore.jsonl"
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    flags |= getattr(os, "O_NOFOLLOW", 0)

    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        data = (
            json.dumps(payload, ensure_ascii=False) + "\n"
        ).encode()

        if os.write(fd, data) != len(data):
            raise OSError("short_audit_write")

        os.fsync(fd)
    finally:
        os.close(fd)

    directory_fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def audited_main(action, directory="/reports"):
    event_id = str(uuid.uuid4())

    def event(name, **details):
        payload = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event_id": event_id,
            "event": name,
            "operation": "restore.technical",
            "target": "goglobal_restore",
            "released": False,
            **details,
        }
        append_event(directory, payload)
        print(json.dumps(payload, ensure_ascii=False), flush=True)

    try:
        event("restore.started", result="started")
    except OSError:
        print(json.dumps({
            "event": "restore.failed",
            "event_id": event_id,
            "reason": "audit_unavailable",
            "released": False,
        }))
        return 1

    try:
        result = action()

        manifest = result.get("manifest", "")
        if not re.fullmatch(
            r"goglobal_[A-Za-z0-9_]+\.manifest\.json",
            manifest,
        ):
            manifest = "redacted"

        event(
            "restore.technical_succeeded",
            result="succeeded",
            manifest=manifest,
            users=int(result["users"]),
            tasks=int(result["tasks"]),
        )
        return 0

    except (Exception, SystemExit) as exc:
        reason = (
            str(exc)
            if isinstance(exc, ValueError)
            else type(exc).__name__
        )
        if not re.fullmatch(r"[a-zA-Z0-9_]+", reason):
            reason = "invalid_backup_or_configuration"

        try:
            event("restore.failed", result="failed", reason=reason)
        except OSError:
            print(json.dumps({
                "event": "restore.failed",
                "event_id": event_id,
                "reason": "audit_unavailable",
                "released": False,
            }))

        return 1