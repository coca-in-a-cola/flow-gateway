"""Unit tests for the synthetic-backend billing gateway (in-process).

Spec section 2.D / AC7-AC8 plus the owner's durable-UNKNOWN requirement
for this slice. No MCP transport involved here -- see
``test_billing_mcp_integration.py`` for the real SDK path and
``test_billing_concurrent_processes.py`` for the multi-OS-process case.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from flow_gateway_independent.billing import (
    AmbiguousBackendOutcomeError,
    BillingGateway,
    SyntheticBillingBackend,
)
from flow_gateway_independent.idempotency import (
    IdempotencyConflictError,
    IdempotencyStore,
    IdempotencyUnknownOutcomeError,
)


def _gateway(tmp_path: Path, **backend_kwargs) -> tuple[BillingGateway, SyntheticBillingBackend, IdempotencyStore]:
    store = IdempotencyStore(tmp_path / "idem.sqlite3")
    backend = SyntheticBillingBackend(**backend_kwargs)
    return BillingGateway(store, backend), backend, store


def test_successful_submission_charges_exactly_once(tmp_path: Path) -> None:
    gateway, backend, store = _gateway(tmp_path)
    try:
        result = gateway.submit("key-1", {"units": 3})
        assert result["idempotent_replay"] is False
        assert result["status"] == "succeeded"
        assert backend.charge_count == 1
    finally:
        store.close()


def test_repeat_same_key_and_payload_replays_without_recharging(tmp_path: Path) -> None:
    gateway, backend, store = _gateway(tmp_path)
    try:
        first = gateway.submit("key-2", {"units": 3})
        second = gateway.submit("key-2", {"units": 3})

        assert first["result"] == second["result"]
        assert second["idempotent_replay"] is True
        # AC7: the paid side effect counter must not grow on replay.
        assert backend.charge_count == 1
    finally:
        store.close()


def test_repeat_same_key_different_payload_is_rejected_without_charging(tmp_path: Path) -> None:
    gateway, backend, store = _gateway(tmp_path)
    try:
        gateway.submit("key-3", {"units": 3})

        with pytest.raises(IdempotencyConflictError):
            gateway.submit("key-3", {"units": 999})
        # AC8: rejected, never executed -- charge count stays at 1.
        assert backend.charge_count == 1
    finally:
        store.close()


def test_ambiguous_backend_outcome_becomes_durable_unknown_and_blocks_retry(tmp_path: Path) -> None:
    def ambiguous_once(key: str, payload: dict) -> str:
        return "ambiguous"

    gateway, backend, store = _gateway(tmp_path, outcome_policy=ambiguous_once)
    try:
        with pytest.raises(AmbiguousBackendOutcomeError):
            gateway.submit("key-4", {"units": 3})
        assert backend.charge_count == 0

        # The owner's explicit requirement: no automatic retry against
        # the backend for a durable UNKNOWN outcome, ever.
        with pytest.raises(IdempotencyUnknownOutcomeError):
            gateway.submit("key-4", {"units": 3})
        assert backend.charge_count == 0
    finally:
        store.close()


def test_declined_payment_is_a_terminal_failure_not_an_unknown(tmp_path: Path) -> None:
    def always_fail(key: str, payload: dict) -> str:
        return "fail"

    gateway, backend, store = _gateway(tmp_path, outcome_policy=always_fail)
    try:
        result = gateway.submit("key-5", {"units": 3})
        assert result["status"] == "failed"
        assert backend.charge_count == 0

        replay = gateway.submit("key-5", {"units": 3})
        assert replay["idempotent_replay"] is True
        assert replay["status"] == "failed"
        assert backend.charge_count == 0
    finally:
        store.close()


def test_ambiguous_outcome_survives_a_gateway_restart(tmp_path: Path) -> None:
    """A restart must not turn a durable UNKNOWN back into a retryable state."""
    db_path = tmp_path / "idem.sqlite3"

    def ambiguous_once(key: str, payload: dict) -> str:
        return "ambiguous"

    backend = SyntheticBillingBackend(outcome_policy=ambiguous_once)
    first_store = IdempotencyStore(db_path)
    first_gateway = BillingGateway(first_store, backend)
    with pytest.raises(AmbiguousBackendOutcomeError):
        first_gateway.submit("key-6", {"units": 3})
    first_store.close()  # process "restarts" here

    second_store = IdempotencyStore(db_path)
    second_gateway = BillingGateway(second_store, backend)
    try:
        with pytest.raises(IdempotencyUnknownOutcomeError):
            second_gateway.submit("key-6", {"units": 3})
        assert backend.charge_count == 0
    finally:
        second_store.close()
