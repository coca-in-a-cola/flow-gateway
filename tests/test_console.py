import hashlib
import json
import sqlite3
import time

import pytest
from starlette.testclient import TestClient

from flow_gateway_independent import console
from flow_gateway_independent.client_registry import ClientRegistry
from flow_gateway_independent.idempotency import IdempotencyStore


@pytest.fixture
def sources(tmp_path, monkeypatch):
    registry, ledger = tmp_path / 'clients.json', tmp_path / 'ledger.db'
    token = ClientRegistry(registry).create('client-a', day_limit=4, month_limit=20)
    store = IdempotencyStore(ledger)
    store.claim_or_get('test-key', {}, budget={'id': 'client-a', 'day_limit': 4, 'month_limit': 20})
    store.record_succeeded('test-key', {'evidence_bytes': 123, 'additional_candidates': 1, 'secret': token, 'url': 'https://private.invalid/'})
    store.close()
    monkeypatch.setattr(console, 'service_status', lambda: {'state': 'active', 'revision': 'a' * 40})
    original = console.status_snapshot
    monkeypatch.setattr(console, 'status_snapshot', lambda: original(registry, ledger))
    return registry, ledger, token


def test_page_and_api_never_expose_credentials_or_attempt_data(sources):
    registry, _, token = sources
    digest = hashlib.sha256(token.encode()).hexdigest()
    with TestClient(console.app) as client:
        page = client.get('/')
        api = client.get('/api/status.json')
        assert page.status_code == api.status_code == 200
        for text in (page.text, api.text):
            assert token not in text and digest not in text
            assert 'https://private.invalid/' not in text and 'test-key' not in text
        for section in ('Ledger overview', 'Clients', 'Recent attempts', 'client-a'):
            assert section in page.text
        data = api.json()
        assert data['ledger']['counts']['SUCCEEDED'] == 1
        assert data['ledger']['today'] == data['ledger']['month'] == 1
        assert data['clients'][0]['day_usage'] == data['clients'][0]['month_usage'] == 1
        assert set(data['recent_attempts'][0]) == {'timestamp', 'outcome', 'elapsed_seconds', 'attribution_path', 'candidates', 'byte_size'}
        assert data['recent_attempts'][0]['byte_size'] == 123
        assert client.get('/healthz').json() == {'status': 'ok'}


def test_corrupt_registry_degrades(sources):
    registry, _, _ = sources
    registry.write_text('{broken')
    with TestClient(console.app) as client:
        response = client.get('/')
        assert response.status_code == 200
        assert 'Degraded' in response.text and 'Client registry unavailable or corrupt' in response.text


def test_missing_ledger_degrades_without_creating_file(sources):
    _, ledger, _ = sources
    ledger.unlink()
    with TestClient(console.app) as client:
        response = client.get('/')
        assert response.status_code == 200
        assert 'Ledger unavailable or corrupt' in response.text
    assert not ledger.exists()


def test_ledger_opened_readonly_and_rejects_writes(sources, monkeypatch):
    _, ledger, _ = sources
    original_connect = sqlite3.connect
    calls = []
    def checked(database, **kwargs):
        assert database.endswith('?mode=ro') and kwargs['uri'] is True
        db = original_connect(database, **kwargs)
        with pytest.raises(sqlite3.OperationalError, match='readonly'):
            db.execute('DELETE FROM idempotency_records')
        db.rollback()
        calls.append(database)
        return db
    monkeypatch.setattr(console.sqlite3, 'connect', checked)
    with TestClient(console.app) as client:
        assert client.get('/api/status.json').json()['ledger']['counts']['SUCCEEDED'] == 1
    assert len(calls) == 1


def test_corrupt_ledger_degrades(sources):
    _, ledger, _ = sources
    ledger.write_bytes(b'corrupt')
    with TestClient(console.app) as client:
        response = client.get('/api/status.json')
        assert response.status_code == 200
        assert 'Ledger unavailable or corrupt' in response.json()['degraded']
