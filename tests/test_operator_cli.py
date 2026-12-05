import hashlib
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

from flow_gateway_independent.client_registry import ClientRegistry
from flow_gateway_independent.idempotency import IdempotencyStore


def run(registry, ledger, *args):
    return subprocess.run([sys.executable, '-m', 'flow_gateway_independent.operator_cli',
                           '--registry', str(registry), '--ledger', str(ledger),
                           'client', *args], capture_output=True, text=True)


def test_client_lifecycle_and_usage(tmp_path):
    registry, ledger = tmp_path / 'clients.json', tmp_path / 'ledger.db'
    store = IdempotencyStore(ledger)
    created = run(registry, ledger, 'create', 'alice', '--day', '3', '--month', '5')
    assert created.returncode == 0
    assert len(created.stdout.splitlines()) == 1
    token = created.stdout.removeprefix('Token: ').strip()
    assert token.startswith('fgc_') and created.stdout.count(token) == 1
    assert 'cannot be recovered' in created.stderr
    original = registry.read_bytes()
    duplicate = run(registry, ledger, 'create', 'alice')
    assert duplicate.returncode != 0 and 'already exists' in duplicate.stderr
    assert registry.read_bytes() == original
    assert registry.stat().st_mode & 0o777 == 0o600
    assert ClientRegistry(registry).resolve(token)
    store.claim_or_get('first-key', {}, budget={'id': 'alice', 'day_limit': 3, 'month_limit': 5})
    for command in ('list', 'show', 'usage'):
        result = run(registry, ledger, command, *([] if command == 'list' else ['alice']))
        assert result.returncode == 0, result.stderr
        assert token not in result.stdout + result.stderr
        assert hashlib.sha256(token.encode()).hexdigest() not in result.stdout + result.stderr
        data = json.loads(result.stdout)
        if command == 'list':
            data = data[0]
        assert data['usage'] == {'day': 1, 'month': 1}
        assert (data['day_limit'], data['month_limit']) == (3, 5)
    assert run(registry, ledger, 'disable', 'alice').returncode == 0
    assert ClientRegistry(registry).resolve(token) is None
    assert run(registry, ledger, 'enable', 'alice').returncode == 0
    assert ClientRegistry(registry).resolve(token)
    assert run(registry, ledger, 'revoke', 'alice').returncode == 0
    assert run(registry, ledger, 'revoke', 'alice').returncode == 0
    assert ClientRegistry(registry).resolve(token) is None
    assert run(registry, ledger, 'enable', 'alice').returncode != 0
    assert run(registry, ledger, 'create', 'alice').returncode != 0
    store.close()


def test_budget_validation_and_missing_files(tmp_path):
    registry, ledger = tmp_path / 'clients.json', tmp_path / 'missing.db'
    assert run(registry, ledger, 'show', 'missing').returncode != 0
    assert not registry.exists() and not ledger.exists()
    assert run(registry, ledger, 'create', 'alice').returncode == 0
    assert run(registry, ledger, 'usage', 'alice').returncode != 0
    assert not ledger.exists()
    assert run(registry, ledger, 'budget', 'set', 'alice', '--day', '4', '--month', '7').returncode == 0
    before = registry.read_bytes()
    assert run(registry, ledger, 'budget', 'set', 'alice', '--day', '4', '--month', '7').returncode == 0
    assert registry.read_bytes() == before
    for value in ('-1', 'abc', str(2**63)):
        assert run(registry, ledger, 'budget', 'set', 'alice', '--day', value, '--month', '7').returncode != 0
        assert registry.read_bytes() == before
    assert run(registry, ledger, 'disable', 'missing').returncode != 0


def test_concurrent_processes_registry(tmp_path):
    registry, ledger = tmp_path / 'clients.json', tmp_path / 'ledger.db'
    def create(i):
        return run(registry, ledger, 'create', f'client_{i % 12}', '--day', '10', '--month', '20')
    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(create, range(60)))
    assert sum(r.returncode == 0 for r in results) == 12
    assert all(r.returncode == 0 or 'already exists' in r.stderr for r in results)
    assert len(ClientRegistry(registry).list_clients()) == 12
    assert registry.stat().st_mode & 0o777 == 0o600
    def update(i):
        return run(registry, ledger, 'budget', 'set', f'client_{i % 12}', '--day', str(i), '--month', '100')
    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(update, range(60)))
    assert all(r.returncode == 0 for r in results)
    assert len(json.loads(registry.read_text())) == 12
