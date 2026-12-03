"""Unit tests for the durable idempotency store.

No network, no MCP transport, no paid backend here -- this is the pure
storage/claim-lifecycle layer in isolation (spec section 2.D, AC7-AC9,
plus the owner's durable-UNKNOWN/no-auto-retry requirement for this
slice).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from flow_gateway_independent.idempotency import (
    MIN_RETENTION_SECONDS,
    CachedOutcome,
    Claim,
    IdempotencyConflictError,
    IdempotencyInProgressError,
    IdempotencyStore,
    IdempotencyUnknownOutcomeError,
    hash_payload,
)


def _clock(start: float = 1_000_000.0):
    """A controllable fake clock so tests can cross the retention window deterministically."""
    state = {"t": start}

    def now() -> float:
        return state["t"]

    def advance(seconds: float) -> None:
        state["t"] += seconds

    return now, advance


def test_hash_payload_is_order_independent() -> None:
    assert hash_payload({"a": 1, "b": 2}) == hash_payload({"b": 2, "a": 1})
    assert hash_payload({"a": 1}) != hash_payload({"a": 2})


def test_claim_then_record_succeeded_replays_without_reclaiming(tmp_path: Path) -> None:
    store = IdempotencyStore(tmp_path / "idem.sqlite3")
    try:
        claim = store.claim_or_get("key-1", {"amount": 5})
        assert isinstance(claim, Claim)
        store.record_succeeded("key-1", {"charge_id": "c1"})

        replay = store.claim_or_get("key-1", {"amount": 5})
        assert isinstance(replay, CachedOutcome)
        assert replay.status == "SUCCEEDED"
        assert replay.result == {"charge_id": "c1"}
    finally:
        store.close()


def test_claim_then_record_failed_replays_the_failure(tmp_path: Path) -> None:
    store = IdempotencyStore(tmp_path / "idem.sqlite3")
    try:
        store.claim_or_get("key-2", {"amount": 5})
        store.record_failed("key-2", {"error": "backend_rejected"})

        replay = store.claim_or_get("key-2", {"amount": 5})
        assert isinstance(replay, CachedOutcome)
        assert replay.status == "FAILED"
        assert replay.result == {"error": "backend_rejected"}
    finally:
        store.close()


def test_same_key_different_payload_is_a_conflict_not_execution(tmp_path: Path) -> None:
    store = IdempotencyStore(tmp_path / "idem.sqlite3")
    try:
        store.claim_or_get("key-3", {"amount": 5})
        store.record_succeeded("key-3", {"charge_id": "c3"})

        with pytest.raises(IdempotencyConflictError) as excinfo:
            store.claim_or_get("key-3", {"amount": 999})
        assert str(excinfo.value) == "конфликт идемпотентного ключа"
    finally:
        store.close()


def test_conflict_is_checked_even_while_the_original_is_still_pending(tmp_path: Path) -> None:
    """A conflicting payload must be rejected even before the original call finishes."""
    store = IdempotencyStore(tmp_path / "idem.sqlite3")
    try:
        store.claim_or_get("key-conflict-pending", {"amount": 5})  # still PENDING, never recorded

        with pytest.raises(IdempotencyConflictError):
            store.claim_or_get("key-conflict-pending", {"amount": 6})
    finally:
        store.close()


def test_concurrent_claim_on_same_key_and_payload_is_in_progress_not_a_second_execution(
    tmp_path: Path,
) -> None:
    """Parallel-processes case: a second claimant must never execute while the first is in flight."""
    store = IdempotencyStore(tmp_path / "idem.sqlite3")
    try:
        first = store.claim_or_get("key-4", {"amount": 5})
        assert isinstance(first, Claim)

        with pytest.raises(IdempotencyInProgressError):
            store.claim_or_get("key-4", {"amount": 5})
    finally:
        store.close()


def test_record_unknown_blocks_all_future_automatic_retries(tmp_path: Path) -> None:
    store = IdempotencyStore(tmp_path / "idem.sqlite3")
    try:
        store.claim_or_get("key-5", {"amount": 5})
        store.record_unknown("key-5")

        with pytest.raises(IdempotencyUnknownOutcomeError):
            store.claim_or_get("key-5", {"amount": 5})
        # Even a *different* payload under the same key must not slip through
        # as a fresh execution -- the ambiguous prior state wins.
        with pytest.raises((IdempotencyUnknownOutcomeError, IdempotencyConflictError)):
            store.claim_or_get("key-5", {"amount": 999})
    finally:
        store.close()


def test_restart_turns_an_orphaned_pending_row_into_durable_unknown(tmp_path: Path) -> None:
    """Simulates a process crash: PENDING claim is never recorded before the store is reopened."""
    db_path = tmp_path / "idem.sqlite3"

    crashed_store = IdempotencyStore(db_path)
    crashed_store.claim_or_get("key-crash", {"amount": 5})
    # Process "crashes" here -- no record_* call, connection just dropped.
    crashed_store.close()

    restarted_store = IdempotencyStore(db_path)
    try:
        with pytest.raises(IdempotencyUnknownOutcomeError):
            restarted_store.claim_or_get("key-crash", {"amount": 5})
    finally:
        restarted_store.close()


def test_successful_outcome_survives_restart_and_is_not_recharged(tmp_path: Path) -> None:
    """AC9: a prior success is still a cache hit after the store is reopened."""
    db_path = tmp_path / "idem.sqlite3"

    first_store = IdempotencyStore(db_path)
    first_store.claim_or_get("key-6", {"amount": 5})
    first_store.record_succeeded("key-6", {"charge_id": "c6"})
    first_store.close()

    second_store = IdempotencyStore(db_path)
    try:
        replay = second_store.claim_or_get("key-6", {"amount": 5})
        assert isinstance(replay, CachedOutcome)
        assert replay.status == "SUCCEEDED"
        assert replay.result == {"charge_id": "c6"}
    finally:
        second_store.close()


def test_record_expires_after_retention_window_and_then_allows_a_fresh_claim(tmp_path: Path) -> None:
    now, advance = _clock()
    store = IdempotencyStore(tmp_path / "idem.sqlite3", now=now)
    try:
        store.claim_or_get("key-7", {"amount": 5})
        store.record_succeeded("key-7", {"charge_id": "c7"})

        advance(MIN_RETENTION_SECONDS + 1)

        fresh = store.claim_or_get("key-7", {"amount": 5})
        assert isinstance(fresh, Claim)
    finally:
        store.close()


def test_retention_below_the_spec_minimum_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        IdempotencyStore(tmp_path / "idem.sqlite3", retention_seconds=60)
