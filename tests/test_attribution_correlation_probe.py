import json
from scripts.attribution_correlation_probe import correlate, digest, response_candidates, uuid_paths


def test_uuid_paths_and_salted_matching():
    value = '12345678-1234-1234-1234-123456789abc'
    salt = b'private'
    candidates = uuid_paths([[[value]]], salt)
    assert candidates == [{'path': '[0][0][0]', 'hash': digest(salt, value)}]
    tile = {'hash': digest(salt, value), 'strategy': 'data_attribute', 'ready_at': 2, 'fetchable_at': 3, 'bytes_sha256': 'a' * 64}
    assert len(correlate(candidates, [tile], set())) == 1
    assert not correlate(candidates, [tile], {tile['hash']})
    assert not correlate(candidates, [{**tile, 'fetchable_at': None}], set())


def test_vrr_reply_and_malformed_are_counted():
    uid = '12345678-1234-1234-1234-123456789abc'
    rows = [['wrb.fr', 'vrrFtb', json.dumps([[[uid]]])], ['wrb.fr', 'vrrFtb', '{'], ['wrb.fr', 'ogiZ0b', json.dumps([uid])]]
    found, errors = response_candidates(json.dumps(rows).encode(), b'salt')
    assert found == [{'path': '[0][0][0]', 'hash': digest(b'salt', uid)}]
    assert errors == 1
