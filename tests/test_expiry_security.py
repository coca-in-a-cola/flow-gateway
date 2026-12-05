import pytest

from flow_gateway_independent.idempotency import (
    CachedOutcome, Claim, IdempotencyInProgressError, IdempotencyStore,
    IdempotencyUnknownOutcomeError,
)


def test_nonterminal_records_never_expire_and_terminal_records_do(tmp_path):
    clock = [1000.0]
    path = tmp_path / 'ledger.db'
    store = IdempotencyStore(path, now=lambda: clock[0])
    store.claim_or_get('unknown', {})
    store.record_unknown('unknown')
    store.claim_or_get('pending', {})
    store.claim_or_get('success', {})
    store.record_succeeded('success', {'value': 42})
    assert store.claim_or_get('success', {}) == CachedOutcome('SUCCEEDED', {'value': 42})
    # Model a heartbeat-renewed live claim while independently advancing retention.
    store._conn.execute("UPDATE idempotency_records SET lease_expires_at = ? WHERE key = ?", (clock[0] + 86402, 'pending'))
    clock[0] += 86401
    with pytest.raises(IdempotencyUnknownOutcomeError):
        store.claim_or_get('unknown', {})
    with pytest.raises(IdempotencyInProgressError):
        store.claim_or_get('pending', {})
    assert isinstance(store.claim_or_get('success', {}), Claim)
    store.close()
    store = IdempotencyStore(path, now=lambda: clock[0])
    with pytest.raises(IdempotencyUnknownOutcomeError):
        store.claim_or_get('pending', {})
    store.close()
