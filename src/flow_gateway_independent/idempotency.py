"""Durable client-idempotency-key store for paid gateway operations.

Behavioral source: docs/behavioral_spec.txt section 2.D ("Защита от
повторной платной отправки") and AC7-AC9, plus the owner's explicit
task brief for this slice: a durable UNKNOWN outcome after an ambiguous
paid submission, with an explicit, permanent ban on automatically
retrying it.

This store is backed by a real SQLite file on disk (never an in-memory
dict), for two separate reasons:

- AC9 requires that a prior successful (or otherwise terminal) result
  survive a process crash/restart -- an in-memory map would simply be
  gone.
- The claim-for-execution step below uses SQLite's own file-level write
  lock (``BEGIN IMMEDIATE``) as the mutual-exclusion primitive, not an
  in-process ``asyncio.Lock``/``threading.Lock``. That is what makes the
  "only one execution per idempotency key" guarantee hold across
  *separate OS processes* sharing this same database file, not merely
  across concurrent coroutines inside a single process.

Nothing in this module calls, mocks the response shape of, or pretends
to be any real paid upstream (Flow or otherwise) -- it only tracks
outcomes that some caller (``flow_gateway_independent.billing``) reports
back to it.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: Spec section 2.D: "БЕЗ повторного исполнения ... отклоняется явной
#: ошибкой «конфликт идемпотентного ключа»" -- the exact owner-mandated
#: phrase, kept verbatim like SINGLE_ACCOUNT_LIMIT_MESSAGE in config.py.
IDEMPOTENCY_CONFLICT_MESSAGE = "конфликт идемпотентного ключа"

#: Spec section 2.D: "минимум на 24 часа".
MIN_RETENTION_SECONDS = 24 * 60 * 60
LEASE_SECONDS = 300


class IdempotencyError(RuntimeError):
    """Base class for all idempotency-store refusals."""


class BudgetExceededError(IdempotencyError):
    """A durable admission limit has been reached."""

    def __init__(self, period: str) -> None:
        super().__init__(f"budget_exceeded_{period}")


class IdempotencyConflictError(IdempotencyError):
    """Same key, different payload -- spec AC8. Never executed silently."""

    def __init__(self, key: str, message: str = IDEMPOTENCY_CONFLICT_MESSAGE) -> None:
        self.key = key
        super().__init__(message)


class IdempotencyInProgressError(IdempotencyError):
    """Same key, same payload, but another claim on it is still executing.

    This is the "parallel processes" case: a second caller (whether a
    concurrent coroutine in this process or a request handled by a
    completely different OS process sharing the same durable store) must
    never be allowed to execute the paid action a second time just
    because the first execution has not finished yet.
    """

    def __init__(self, key: str) -> None:
        self.key = key
        super().__init__(
            f"idempotency key {key!r} is already being executed by another in-flight "
            "request; this call will not execute (or re-execute) the paid action"
        )


class IdempotencyUnknownOutcomeError(IdempotencyError):
    """The prior submission under this key had an ambiguous/unknown outcome.

    This is the durable UNKNOWN state: a previous attempt to execute the
    paid action under this key was interrupted (process crash, or the
    backend call itself returned an ambiguous result -- e.g. the request
    may or may not have reached/charged a paid upstream) before a
    definite success/failure outcome could be recorded. Per the owner's
    explicit requirement, this state is durable and callers are NEVER
    automatically retried against the backend for it -- not by this
    store, and not by any caller that respects this exception.
    """

    def __init__(self, key: str) -> None:
        self.key = key
        super().__init__(
            f"idempotency key {key!r} has a durable UNKNOWN outcome from a prior "
            "ambiguous submission; it will not be retried automatically -- manual "
            "reconciliation against the paid backend's own record is required"
        )


# Terminal, replayable outcomes.
STATUS_SUCCEEDED = "SUCCEEDED"
STATUS_FAILED = "FAILED"
# Non-terminal / ambiguous outcomes -- never replay a result for these.
STATUS_PENDING = "PENDING"
STATUS_UNKNOWN = "UNKNOWN"

_TERMINAL_STATUSES = frozenset({STATUS_SUCCEEDED, STATUS_FAILED})


def hash_payload(payload: Any) -> str:
    """Canonical content hash of a JSON-serializable payload.

    Key order never changes the hash (``sort_keys=True``), so two
    semantically identical payloads submitted with differently ordered
    dict literals are correctly treated as "the same payload".
    """
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class CachedOutcome:
    """A previously recorded terminal outcome, returned without re-execution."""

    status: str  # STATUS_SUCCEEDED or STATUS_FAILED
    result: Any


@dataclass(frozen=True)
class Claim:
    """Ownership of a fresh execution for ``key``.

    The holder of a ``Claim`` is the only caller allowed to run the paid
    action and must call exactly one of
    ``IdempotencyStore.record_succeeded``/``record_failed``/``record_unknown``
    afterwards.
    """

    key: str
    payload_hash: str


class IdempotencyStore:
    """SQLite-backed durable store mapping idempotency key -> outcome."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        retention_seconds: float = MIN_RETENTION_SECONDS,
        now: "Any" = time.time,
    ) -> None:
        if retention_seconds < MIN_RETENTION_SECONDS:
            raise ValueError(
                f"retention_seconds must be >= {MIN_RETENTION_SECONDS} (spec: "
                "\"минимум на 24 часа\"), got {retention_seconds}"
            )
        self._db_path = Path(db_path)
        self._retention_seconds = retention_seconds
        self._now = now
        self._owner_id = secrets.token_hex(16)
        self._stop_heartbeat = threading.Event()
        self._transaction_lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self._db_path),
            isolation_level=None,  # we manage transactions explicitly below
            check_same_thread=False,
        )
        self._conn.execute("PRAGMA busy_timeout = 5000")
        # Switching a fresh database to WAL may return SQLITE_BUSY immediately,
        # even with busy_timeout, while another process initializes it.
        deadline = time.monotonic() + 5
        while True:
            try:
                self._conn.execute("PRAGMA journal_mode = WAL")
                break
            except sqlite3.OperationalError as exc:
                if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY or time.monotonic() >= deadline:
                    self._conn.close()
                    raise
                time.sleep(0.01)
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS idempotency_records (
                key TEXT PRIMARY KEY,
                payload_hash TEXT NOT NULL,
                status TEXT NOT NULL,
                result_json TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                expires_at REAL NOT NULL
            )
            """
        )
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            columns = {row[1] for row in self._conn.execute("PRAGMA table_info(idempotency_records)")}
            if "owner_id" not in columns:
                self._conn.execute("ALTER TABLE idempotency_records ADD COLUMN owner_id TEXT")
            if "lease_expires_at" not in columns:
                self._conn.execute("ALTER TABLE idempotency_records ADD COLUMN lease_expires_at REAL")
            self._conn.execute("CREATE TABLE IF NOT EXISTS budget_usage (client_id TEXT NOT NULL, claimed_at REAL NOT NULL)")
            self._conn.execute("CREATE INDEX IF NOT EXISTS budget_usage_client_time ON budget_usage(client_id, claimed_at)")
            self._conn.execute("COMMIT")
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._reconcile_orphaned_pending_on_open()
        self._heartbeat = threading.Thread(target=self._heartbeat_loop, daemon=True)
        self._heartbeat.start()

    def _heartbeat_loop(self) -> None:
        conn = sqlite3.connect(str(self._db_path), isolation_level=None, timeout=5)
        try:
            while not self._stop_heartbeat.wait(LEASE_SECONDS / 3):
                try:
                    now = self._now()
                    conn.execute("UPDATE idempotency_records SET lease_expires_at = ? WHERE owner_id = ? AND status = ? AND lease_expires_at > ?", (now + LEASE_SECONDS, self._owner_id, STATUS_PENDING, now))
                except sqlite3.Error:
                    pass  # expiry is fail-closed; never resurrect a lost lease
        finally:
            conn.close()

    def close(self) -> None:
        self._stop_heartbeat.set()
        self._heartbeat.join()
        self._conn.execute("UPDATE idempotency_records SET status = ?, updated_at = ? WHERE status = ? AND owner_id = ?", (STATUS_UNKNOWN, self._now(), STATUS_PENDING, self._owner_id))
        self._conn.close()

    def __enter__(self) -> "IdempotencyStore":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- restart / crash reconciliation ---------------------------------

    def _reconcile_orphaned_pending_on_open(self) -> None:
        """Reconcile expired or legacy ownerless claims; never reclaim them."""
        now = self._now()
        self._conn.execute(
            """
            UPDATE idempotency_records
            SET status = ?, result_json = NULL, updated_at = ?
            WHERE status = ? AND (owner_id IS NULL OR lease_expires_at IS NULL OR lease_expires_at <= ?)
            """,
            (STATUS_UNKNOWN, now, STATUS_PENDING, now),
        )

    # -- claim / record lifecycle -----------------------------------------

    def claim_or_get(self, key: str, payload: Any, *, budget: dict | None = None) -> Claim | CachedOutcome:
        # One connection is shared by tool worker threads; serialize complete
        # transactions and finalizations, in addition to SQLite's process lock.
        with self._transaction_lock:
            return self._claim_or_get(key, payload, budget=budget)

    def _claim_or_get(self, key: str, payload: Any, *, budget: dict | None = None) -> Claim | CachedOutcome:
        """Atomically claim ``key`` for execution, or return its recorded outcome.

        Returns a :class:`Claim` when this caller is the one that must
        now actually execute the paid action. Returns a
        :class:`CachedOutcome` when a prior execution with the exact same
        key and payload already reached a terminal state (AC7).

        Raises:
            IdempotencyConflictError: same key, different payload (AC8).
            IdempotencyInProgressError: same key/payload, another
                execution (this process or another) is still running.
            IdempotencyUnknownOutcomeError: same key/payload, but the
                prior attempt's outcome is a durable UNKNOWN -- this call
                will not trigger a retry against the backend.
        """
        payload_hash = hash_payload(payload)

        self._conn.execute("BEGIN IMMEDIATE")
        try:
            now = self._now()
            self._conn.execute("UPDATE idempotency_records SET status = ?, updated_at = ? WHERE key = ? AND status = ? AND (owner_id IS NULL OR lease_expires_at IS NULL OR lease_expires_at <= ?)", (STATUS_UNKNOWN, now, key, STATUS_PENDING, now))
            row = self._conn.execute(
                "SELECT payload_hash, status, result_json, expires_at FROM idempotency_records WHERE key = ?",
                (key,),
            ).fetchone()

            if row is not None and row[1] in _TERMINAL_STATUSES and row[3] <= now:
                # Only definite outcomes may expire; ambiguous/in-flight claims must block retries.
                self._conn.execute("DELETE FROM idempotency_records WHERE key = ?", (key,))
                row = None

            if row is None:
                if budget is not None:
                    client_id = budget["id"]
                    # Rolling windows are 24 hours and 30 days. Future events
                    # remain counted if the wall clock moves backwards.
                    day, month = self._conn.execute(
                        "SELECT COUNT(*) FILTER (WHERE claimed_at > ?), COUNT(*) "
                        "FROM budget_usage WHERE client_id = ? AND claimed_at > ?",
                        (now - 86400, client_id, now - 30 * 86400),
                    ).fetchone()
                    if day >= budget["day_limit"]:
                        raise BudgetExceededError("day")
                    if month >= budget["month_limit"]:
                        raise BudgetExceededError("month")
                    self._conn.execute("INSERT INTO budget_usage VALUES (?, ?)", (client_id, now))
                expires_at = now + self._retention_seconds
                self._conn.execute(
                    """
                    INSERT INTO idempotency_records
                        (key, payload_hash, status, result_json, created_at, updated_at, expires_at, owner_id, lease_expires_at)
                    VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?)
                    """,
                    (key, payload_hash, STATUS_PENDING, now, now, expires_at, self._owner_id, now + LEASE_SECONDS),
                )
                self._conn.execute("COMMIT")
                return Claim(key=key, payload_hash=payload_hash)

            existing_hash, status, result_json, _expires_at = row
            self._conn.execute("COMMIT")  # read-only from here, release the write lock promptly

            if existing_hash != payload_hash:
                raise IdempotencyConflictError(key)
            if status == STATUS_PENDING:
                raise IdempotencyInProgressError(key)
            if status == STATUS_UNKNOWN:
                raise IdempotencyUnknownOutcomeError(key)
            if status in _TERMINAL_STATUSES:
                return CachedOutcome(status=status, result=json.loads(result_json) if result_json else None)
            raise AssertionError(f"unreachable idempotency status: {status!r}")  # pragma: no cover
        except BaseException:
            try:
                self._conn.execute("ROLLBACK")
            except sqlite3.OperationalError:
                pass  # nothing to roll back if we already committed above
            raise

    def _record(self, key: str, status: str, result: Any) -> None:
        with self._transaction_lock:
            self._record_locked(key, status, result)

    def _record_locked(self, key: str, status: str, result: Any) -> None:
        now = self._now()
        result_json = json.dumps(result) if result is not None else None
        updated = self._conn.execute(
            "UPDATE idempotency_records SET status = ?, result_json = ?, updated_at = ? WHERE key = ? AND status = ? AND owner_id = ? AND lease_expires_at > ?",
            (status, result_json, now, key, STATUS_PENDING, self._owner_id, now),
        )
        if updated.rowcount != 1:
            raise IdempotencyUnknownOutcomeError(key)

    def record_succeeded(self, key: str, result: Any) -> None:
        """Finalize ``key`` as a successful, replayable terminal outcome."""
        self._record(key, STATUS_SUCCEEDED, result)

    def record_failed(self, key: str, result: Any) -> None:
        """Finalize ``key`` as a definite, replayable failure (no charge occurred)."""
        self._record(key, STATUS_FAILED, result)

    def record_unknown(self, key: str) -> None:
        """Finalize ``key`` as a durable UNKNOWN outcome (ambiguous submission).

        No automatic retry will ever be attempted against this record by
        this store; a future ``claim_or_get`` with the same key raises
        :class:`IdempotencyUnknownOutcomeError` instead of re-claiming it.
        """
        self._record(key, STATUS_UNKNOWN, None)
