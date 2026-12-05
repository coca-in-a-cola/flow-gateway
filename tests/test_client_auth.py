import json
import logging
import sqlite3

from starlette.testclient import TestClient

from flow_gateway_independent.app import build_https_mcp_app, build_mcp_server
from flow_gateway_independent.auth import GatewayBearerToken
from flow_gateway_independent.billing import BillingGateway, SyntheticBillingBackend
from flow_gateway_independent.client_registry import ClientRegistry
from flow_gateway_independent.idempotency import IdempotencyStore
from flow_gateway_independent.runtime import _parse_args


def test_client_auth_dispatch_reload_and_fail_closed(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    registry = ClientRegistry(tmp_path / 'clients.json')
    client_token = registry.create('client', day_limit=1, month_limit=2, allowed_tools=('submit_billable_operation',))
    restricted = registry.create('restricted', day_limit=1, month_limit=2, allowed_tools=('ping',))
    disabled = registry.create('disabled', day_limit=1, month_limit=2)
    revoked = registry.create('revoked', day_limit=1, month_limit=2)
    registry.update('disabled', enabled=False)
    registry.update('revoked', revoked=True)
    store = IdempotencyStore(tmp_path / 'ledger.db')
    backend = SyntheticBillingBackend(outcome_policy=lambda *_: 'fail')
    app = build_https_mcp_app(build_mcp_server(billing_gateway=BillingGateway(store, backend)),
                              GatewayBearerToken('owner-test'), registry=registry)
    headers = {'accept': 'application/json, text/event-stream'}
    def request(http, token, body, session=None):
        h = {**headers, 'authorization': 'Bearer ' + token}
        if session:
            h['mcp-session-id'] = session
        return http.post('/mcp', headers=h, json=body)
    initialize = {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
        'protocolVersion': '2025-03-26', 'capabilities': {}, 'clientInfo': {'name': 'test', 'version': '1'}}}
    call = {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {
        'name': 'submit_billable_operation', 'arguments': {'idempotency_key': 'client-key-01', 'payload': {}}}}
    with TestClient(app, base_url='https://localhost:8443') as http:
        for token in ('unknown-test', disabled, revoked):
            response = request(http, token, initialize)
            assert response.status_code == 401
            assert response.json() == {'error': 'unauthorized', 'message': 'Missing or invalid gateway bearer token'}
        assert request(http, client_token, initialize).status_code == 200
        assert http.post('/mcp', headers={**headers, 'authorization': 'Bearer ' + restricted, 'host': 'evil.example', 'content-type': 'application/json'}, json=call).status_code == 421
        assert http.post('/mcp', headers={**headers, 'authorization': 'Bearer ' + restricted, 'origin': 'https://evil.example', 'content-type': 'application/json'}, json=call).status_code == 403
        assert http.post('/operator', headers={'authorization': 'Bearer ' + restricted}).status_code == 401
        denied = request(http, restricted, call)
        assert denied.status_code == 403 and denied.json()['error'] == 'tool_not_allowed'
        with sqlite3.connect(tmp_path / 'ledger.db') as db:
            assert db.execute('select count(*) from idempotency_records').fetchone()[0] == 0
        for token, key in ((client_token, 'client-key-01'), ('owner-test', 'owner-key-01')):
            init = request(http, token, initialize)
            assert init.status_code == 200
            sid = init.headers['mcp-session-id']
            notice = {'jsonrpc': '2.0', 'method': 'notifications/initialized'}
            assert request(http, token, notice, sid).status_code == 202
            call['params']['arguments']['idempotency_key'] = key
            result = request(http, token, call, sid)
            assert result.status_code == 200
            assert 'synthetic_backend_declined' in result.text
        with sqlite3.connect(tmp_path / 'ledger.db') as db:
            assert db.execute('select count(*) from idempotency_records').fetchone()[0] == 2
        assert backend.charge_count == 0
        registry.update('client', revoked=True)
        assert request(http, client_token, initialize).status_code == 401
        registry.path.write_text('{broken')
        assert request(http, restricted, initialize).status_code == 401
        assert request(http, 'owner-test', initialize).status_code == 200
        assert http.post('/operator', headers={'authorization': 'Bearer ' + restricted}).status_code == 401
    for token in (client_token, restricted, disabled, revoked):
        assert token not in caplog.text
        assert all(token not in record.getMessage() for record in caplog.records)
    store.close()


def test_registry_configuration_is_operator_controlled():
    opts = _parse_args(['--https-port', '1234', '--http-port', '1235', '--tls-certfile', 'cert',
                        '--tls-keyfile', 'key', '--bearer-token-file', 'token',
                        '--client-registry-file', '/private/clients.json'])
    assert opts.client_registry_file == '/private/clients.json'


def test_structurally_corrupt_registry_fails_closed(tmp_path):
    registry = ClientRegistry(tmp_path / 'clients.json')
    token = registry.create('client', day_limit=1, month_limit=1)
    records = json.loads(registry.path.read_text())
    records['client']['enabled'] = 'true'
    registry.path.write_text(json.dumps(records))
    app = build_https_mcp_app(build_mcp_server(), GatewayBearerToken('owner'), registry=registry)
    with TestClient(app, base_url='https://localhost:8443') as http:
        assert http.post('/mcp', headers={'authorization': 'Bearer ' + token}).status_code == 401
        assert http.post('/mcp', headers={'authorization': 'Bearer owner'}).status_code != 401
