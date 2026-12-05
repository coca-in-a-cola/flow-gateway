import pytest
from flow_gateway_independent.idempotency import IdempotencyStore, IdempotencyInProgressError, IdempotencyUnknownOutcomeError


def test_live_foreign_claim_is_not_reconciled(tmp_path):
    path = tmp_path / 'db.sqlite'
    first = IdempotencyStore(path)
    first.claim_or_get('key-live', {'a': 1})
    second = IdempotencyStore(path)
    try:
        with pytest.raises(IdempotencyInProgressError):
            second.claim_or_get('key-live', {'a': 1})
        first.record_succeeded('key-live', {'ok': True})
        assert second.claim_or_get('key-live', {'a': 1}).result == {'ok': True}
    finally:
        second.close()
        first.close()


def test_expired_claim_is_unknown_and_never_reclaimed(tmp_path):
    path = tmp_path / 'db.sqlite'
    now = [1000.0]
    first = IdempotencyStore(path, now=lambda: now[0])
    first.claim_or_get('key-expired', {})
    now[0] += 100000
    second = IdempotencyStore(path, now=lambda: now[0])
    try:
        with pytest.raises(IdempotencyUnknownOutcomeError):
            first.record_succeeded('key-expired', {'ok': True})
        for _ in range(2):
            with pytest.raises(IdempotencyUnknownOutcomeError):
                second.claim_or_get('key-expired', {})
    finally:
        second.close()
        first.close()
