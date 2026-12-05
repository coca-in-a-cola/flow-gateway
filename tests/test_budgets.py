import multiprocessing
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest
from starlette.testclient import TestClient

from flow_gateway_independent.app import build_https_mcp_app, build_mcp_server
from flow_gateway_independent.auth import GatewayBearerToken
from flow_gateway_independent.billing import BillingGateway, SyntheticBillingBackend
from flow_gateway_independent.client_registry import ClientRegistry
from flow_gateway_independent.idempotency import BudgetExceededError, IdempotencyStore, IdempotencyUnknownOutcomeError


def principal(day=2, month=10):
    return {'id': 'alice', 'day_limit': day, 'month_limit': month}


def counts(path):
    with sqlite3.connect(path) as db:
        return (db.execute('select count(*) from budget_usage').fetchone()[0],
                db.execute('select count(*) from idempotency_records').fetchone()[0])


def test_boundaries_rolling_and_replay(tmp_path):
    now = [10000000.0]
    path = tmp_path / 'ledger.db'
    store = IdempotencyStore(path, now=lambda: now[0])
    backend = SyntheticBillingBackend()
    gateway = BillingGateway(store, backend)
    budget = principal(day=2, month=3)
    first = gateway.submit('first', {}, budget=budget)
    gateway.submit('second', {}, budget=budget)
    with pytest.raises(BudgetExceededError, match='budget_exceeded_day'):
        gateway.submit('third', {}, budget=budget)
    assert gateway.submit('first', {}, budget=budget)['result'] == first['result']
    assert counts(path) == (2, 2)
    now[0] += 86400
    gateway.submit('third', {}, budget=budget)
    with pytest.raises(BudgetExceededError, match='budget_exceeded_month'):
        gateway.submit('fourth', {}, budget=budget)
    assert counts(path) == (3, 3) and backend.charge_count == 3
    now[0] += 30 * 86400
    gateway.submit('fourth', {}, budget=budget)
    assert counts(path) == (4, 4)
    store.close()


def test_parallel_shared_connection_limit(tmp_path):
    path = tmp_path / 'ledger.db'
    store = IdempotencyStore(path)
    backend = SyntheticBillingBackend()
    gateway = BillingGateway(store, backend)
    def run(i):
        try:
            gateway.submit(f'key-{i}', {}, budget=principal(day=5))
            return True
        except BudgetExceededError:
            return False
    with ThreadPoolExecutor(max_workers=20) as pool:
        results = list(pool.map(run, range(50)))
    assert sum(results) == 5
    assert counts(path) == (5, 5) and backend.charge_count == 5
    store.close()


def process_attempt(path, i, start, results):
    store = IdempotencyStore(path)
    start.wait()
    try:
        store.claim_or_get(f'process-{i}', {}, budget=principal(day=4))
        results.put('claimed')
    except BudgetExceededError:
        results.put('denied')
    finally:
        store.close()


def test_parallel_processes_limit(tmp_path):
    path = tmp_path / 'ledger.db'
    ctx = multiprocessing.get_context('fork')
    start = ctx.Event()
    results = ctx.Queue()
    workers = [ctx.Process(target=process_attempt, args=(path, i, start, results)) for i in range(16)]
    for worker in workers:
        worker.start()
    start.set()
    for worker in workers:
        worker.join(15)
        assert worker.exitcode == 0
    outcomes = [results.get(timeout=2) for _ in workers]
    assert outcomes.count('claimed') == 4 and outcomes.count('denied') == 12
    assert counts(path) == (4, 4)


def crash_after_claim(path):
    store = IdempotencyStore(path)
    store.claim_or_get('crashed', {}, budget=principal(day=1))
    os._exit(0)


def test_crash_after_claim_keeps_reservation(tmp_path):
    path = tmp_path / 'ledger.db'
    process = multiprocessing.get_context('fork').Process(target=crash_after_claim, args=(path,))
    process.start()
    process.join(10)
    assert process.exitcode == 0
    store = IdempotencyStore(path, now=lambda: __import__('time').time() + 301)
    with pytest.raises(IdempotencyUnknownOutcomeError):
        store.claim_or_get('crashed', {}, budget=principal(day=1))
    with pytest.raises(BudgetExceededError, match='budget_exceeded_day'):
        store.claim_or_get('new', {}, budget=principal(day=1))
    assert counts(path) == (1, 1)
    store.close()


def test_http_budget_and_owner(tmp_path):
    path = tmp_path / 'ledger.db'
    registry = ClientRegistry(tmp_path / 'clients.json')
    token = registry.create('alice', day_limit=1, month_limit=2)
    store = IdempotencyStore(path)
    backend = SyntheticBillingBackend()
    app = build_https_mcp_app(build_mcp_server(billing_gateway=BillingGateway(store, backend)), GatewayBearerToken('owner'), registry=registry)
    headers = {'accept': 'application/json, text/event-stream'}
    init = {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2025-03-26', 'capabilities': {}, 'clientInfo': {'name': 'test', 'version': '1'}}}
    with TestClient(app, base_url='https://localhost:8443') as http:
        def session(bearer):
            h = {**headers, 'authorization': 'Bearer ' + bearer}
            sid = http.post('/mcp', headers=h, json=init).headers['mcp-session-id']
            h['mcp-session-id'] = sid
            assert http.post('/mcp', headers=h, json={'jsonrpc': '2.0', 'method': 'notifications/initialized'}).status_code == 202
            return h
        def submit(h, key):
            return http.post('/mcp', headers=h, json={'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'submit_billable_operation', 'arguments': {'idempotency_key': key, 'payload': {}}}})
        client = session(token)
        owner = session('owner')
        assert 'succeeded' in submit(client, 'client-key-1').text
        assert 'idempotent_replay' in submit(client, 'client-key-1').text
        assert 'budget_exceeded_day' in submit(client, 'client-key-2').text
        assert 'succeeded' in submit(owner, 'owner-key-01').text
        assert 'succeeded' in submit(owner, 'owner-key-02').text
        assert counts(path) == (1, 3) and backend.charge_count == 3
    store.close()
