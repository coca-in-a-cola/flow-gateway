"""Local operator-managed client credentials."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
from datetime import datetime, timezone
from typing import Iterator


class ClientRegistry:
    """Store token digests with serialized, atomic cross-process updates."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.lock_path = self.path.with_name(self.path.name + ".lock")

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _read(self) -> dict:
        try:
            with self.path.open(encoding="utf-8") as source:
                value = json.load(source)
        except FileNotFoundError:
            return {}
        if not isinstance(value, dict):
            raise ValueError("invalid client registry")
        for client_id, record in value.items():
            if (not isinstance(client_id, str) or not isinstance(record, dict)
                or record.get("id") != client_id
                or not isinstance(record.get("token_hash"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", record["token_hash"])
                or type(record.get("enabled")) is not bool
                or type(record.get("revoked")) is not bool
                or not isinstance(record.get("allowed_tools"), list)
                or not record["allowed_tools"]
                or any(not isinstance(tool, str) or not tool for tool in record["allowed_tools"])
                or any(type(record.get(key)) is not int or record[key] < 0 for key in ("day_limit", "month_limit"))):
                raise ValueError("invalid client registry")
        return value

    def _write(self, records: dict) -> None:
        fd, temporary = tempfile.mkstemp(prefix=".clients-", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as target:
                json.dump(records, target, sort_keys=True, separators=(",", ":"))
                target.flush()
                os.fsync(target.fileno())
            os.replace(temporary, self.path)
            directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def create(self, client_id: str, *, day_limit: int, month_limit: int,
               allowed_tools: tuple[str, ...] = ("submit_billable_operation",)) -> str | None:
        """Create once and return the credential; existing IDs are never rotated."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", client_id):
            raise ValueError("invalid client id")
        if any(isinstance(n, bool) or not isinstance(n, int) or n < 0 for n in (day_limit, month_limit)):
            raise ValueError("limits must be non-negative integers")
        if not allowed_tools or any(not isinstance(tool, str) or not tool for tool in allowed_tools):
            raise ValueError("allowed tools must be nonempty strings")
        with self._locked():
            records = self._read()
            if client_id in records:
                return None
            token = "fgc_" + secrets.token_urlsafe(32)
            now = datetime.now(timezone.utc).isoformat()
            records[client_id] = {
                "id": client_id, "token_hash": hashlib.sha256(token.encode()).hexdigest(),
                "prefix": token[:12], "created_at": now, "updated_at": now,
                "enabled": True, "revoked": False, "allowed_tools": list(allowed_tools),
                "day_limit": day_limit, "month_limit": month_limit,
            }
            self._write(records)
            return token

    def resolve(self, token: str) -> dict | None:
        digest = hashlib.sha256(token.encode()).hexdigest()
        with self._locked():
            for record in self._read().values():
                if hmac.compare_digest(record["token_hash"], digest):
                    if not record["enabled"] or record["revoked"]:
                        return None
                    return {key: value for key, value in record.items() if key != "token_hash"}
        return None

    def list_clients(self) -> list[dict]:
        with self._locked():
            return [{key: value for key, value in record.items() if key != "token_hash"}
                    for record in self._read().values()]

    def update(self, client_id: str, *, enabled: bool | None = None,
               revoked: bool = False, day_limit: int | None = None,
               month_limit: int | None = None) -> None:
        if enabled is not None and not isinstance(enabled, bool):
            raise ValueError("enabled must be boolean")
        for limit in (day_limit, month_limit):
            if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 0):
                raise ValueError("limits must be non-negative integers")
        with self._locked():
            records = self._read()
            record = records[client_id]
            changes = {}
            if enabled is not None:
                if enabled and record["revoked"]:
                    raise ValueError("revoked clients cannot be enabled")
                changes["enabled"] = enabled
            if revoked:
                changes.update(revoked=True, enabled=False)
            if day_limit is not None:
                changes["day_limit"] = day_limit
            if month_limit is not None:
                changes["month_limit"] = month_limit
            if any(record[key] != value for key, value in changes.items()):
                record.update(changes, updated_at=datetime.now(timezone.utc).isoformat())
                self._write(records)
