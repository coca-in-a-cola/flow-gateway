import asyncio
import base64
import json
import time

import pytest

from flow_gateway_independent.flow_driver import FlowBrowserBackend, WebSocketCdpLink, _parse_create_reply

OWN = '11111111-1111-4111-8111-111111111111'
OTHER = '22222222-2222-4222-8222-222222222222'
WORKFLOW = '33333333-3333-4333-8333-333333333333'


def payload(identity):
    return [[[ [None, None, None, [None, None, None, None, identity]] ]]]


def reply(payload):
    return ")]}'\n42\n" + json.dumps([["wrb.fr", "vrrFtb", json.dumps(payload), None, None, None]]) + "\n"


def rejection():
    return json.dumps([["wrb.fr", "vrrFtb", None, None, None, [7, "QUOTA_EXCEEDED"]]])


class Socket:
    def __init__(self):
        self.sent = []
    async def send(self, value):
        self.sent.append(json.loads(value))


@pytest.mark.asyncio
async def test_stream_captures_buffered_and_cancelled_reply():
    socket = Socket()
    link = WebSocketCdpLink(socket)
    link.arm_create_capture()
    text = reply(payload(OWN))
    raw = text.encode()
    await link._capture_event({'method': 'Network.requestWillBeSent', 'params': {'requestId': 'one', 'request': {'method': 'POST', 'url': 'https://flow.google.com/_/x/data/batchexecute?rpcids=vrrFtb'}}})
    await link._capture_event({'method': 'Network.responseReceived', 'params': {'requestId': 'one'}})
    command = socket.sent[-1]
    assert command['method'] == 'Network.streamResourceContent'
    await link._capture_event({'id': command['id'], 'result': {'bufferedData': base64.b64encode(raw[:20]).decode()}})
    await link._capture_event({'method': 'Network.dataReceived', 'params': {'requestId': 'one', 'data': base64.b64encode(raw[20:]).decode()}})
    await link._capture_event({'method': 'Network.loadingFailed', 'params': {'requestId': 'one'}})
    assert link.create_capture_result() == ('identified', [OWN])
    assert link.create_capture_diagnostics()['responses_parsed'] == 1
    assert link.create_capture_diagnostics()['observed_response_methods'] == ['vrrFtb']


@pytest.mark.asyncio
async def test_response_method_diagnostics_exclude_payloads_and_invalid_tokens():
    link = WebSocketCdpLink(Socket(), create_rpc_method='custom')
    body = json.dumps([["wrb.fr", "ABC123", "secret-payload"],
                       ["wrb.fr", "https://secret.example/id", "secret-payload"]]).encode()
    link._capture_requests['private-id'] = {'buffer': body, 'chunks': [], 'response_seen': True}
    diagnostic = link.create_capture_diagnostics()
    assert diagnostic['observed_response_methods'] == ['ABC123']
    assert 'secret' not in json.dumps(diagnostic)
    assert 'private-id' not in json.dumps(diagnostic)


@pytest.mark.asyncio
async def test_parse_failure_diagnostics_are_sanitized():
    socket = Socket()
    link = WebSocketCdpLink(socket, create_rpc_method='custom')
    link.arm_create_capture()
    await link._capture_event({'method': 'Network.requestWillBeSent', 'params': {'requestId': 'one', 'request': {'method': 'POST', 'url': 'https://flow.google.com/_/x/data/batchexecute?rpcids=custom'}}})
    await link._capture_event({'method': 'Network.responseReceived', 'params': {'requestId': 'one', 'response': {'headers': {'Content-Encoding': 'gzip'}}}})
    command = socket.sent[-1]
    await link._capture_event({'id': command['id'], 'result': {'bufferedData': base64.b64encode(b'not json secret-value').decode()}})
    diagnostic = link.create_capture_diagnostics()
    assert diagnostic == {'target_responses_seen': 1, 'post_bodies_seen': 0, 'observed_request_methods': [], 'websocket_frames_seen': 0, 'responses_seen': 1, 'responses_parsed': 0, 'base64': True, 'streamed': True, 'compressed': True, 'network_enabled_before_navigation': False, 'observed_response_methods': [], 'parse_failure_reasons': {'invalid_frame': 1}}
    assert 'secret-value' not in json.dumps(diagnostic)


@pytest.mark.asyncio
async def test_target_counters_and_request_methods_are_sanitized():
    from urllib.parse import urlencode
    link = WebSocketCdpLink(Socket())
    link.arm_create_capture()
    body = urlencode({'f.req': json.dumps([[['ogiZ0b', 'secret-prompt'], ['ABC123', 'secret-media'], ['ogiZ0b', 'secret-cookie'], ['secret-url', 'secret']]])})
    for request in [
        {'method': 'POST', 'url': 'https://flow.google.com/x/batchexecute?secret-query', 'postData': body, 'headers': {'Cookie': 'secret-cookie'}},
        {'method': 'POST', 'url': 'https://other.invalid/secret', 'hasPostData': True},
        {'method': 'GET', 'url': 'https://other.invalid/secret'},
    ]:
        await link._capture_event({'method': 'Network.requestWillBeSent', 'params': {'requestId': 'secret-id', 'request': request}})
    for method in ('Network.responseReceived', 'Network.responseReceived', 'Network.webSocketFrameSent', 'Network.webSocketFrameReceived'):
        await link._capture_event({'method': method, 'params': {'requestId': 'secret-id', 'response': {'payloadData': 'secret-payload'}}})
    diagnostic = link.create_capture_diagnostics()
    assert diagnostic['target_responses_seen'] == 2
    assert diagnostic['post_bodies_seen'] == 2
    assert diagnostic['observed_request_methods'] == ['ABC123', 'ogiZ0b']
    assert diagnostic['websocket_frames_seen'] == 2
    assert 'secret' not in json.dumps(diagnostic)
    link.arm_create_capture()
    diagnostic = link.create_capture_diagnostics()
    assert diagnostic['target_responses_seen'] == diagnostic['post_bodies_seen'] == diagnostic['websocket_frames_seen'] == 0
    assert diagnostic['observed_request_methods'] == []


def test_framed_rejection_and_incomplete_are_distinct():
    assert _parse_create_reply(rejection()) == ('refused', [])
    assert _parse_create_reply(rejection()[:20]) == ('pending', [])
    assert _parse_create_reply(reply(payload(OWN + ',' + OTHER))) == ('identified', [OWN, OTHER])


class Tiles:
    def __init__(self, state, ids, loaded=True):
        self.state, self.ids, self.loaded = state, ids, loaded
        self.selectors = []
    def create_capture_result(self):
        return self.state
    async def evaluate(self, expression):
        if 'getAttribute' in expression:
            return json.dumps(self.ids)
        if 'currentSrc' in expression:
            self.selectors.append(expression)
            return 'https://example.invalid/image' if self.loaded else None
        if 'composerPageState' in expression:
            return {}
        return ''


@pytest.fixture(autouse=True)
def tile_bytes(monkeypatch):
    original = FlowBrowserBackend._fetch_evidence_bytes
    async def fetch(self, link, url):
        if isinstance(link, Tiles):
            return 'image/png', b'\x89PNG\r\n\x1a\n' + b'valid image fixture'
        return await original(self, link, url)
    monkeypatch.setattr(FlowBrowserBackend, '_fetch_evidence_bytes', fetch)


@pytest.mark.asyncio
@pytest.mark.parametrize('ready,expected', [({OWN, OTHER}, OWN), ({OTHER}, OTHER)])
async def test_ordered_candidates_choose_first_verified(tmp_path, ready, expected):
    link = Tiles(('identified', [OWN, OTHER]), [OWN, OTHER])
    async def evaluate(expression):
        if 'getAttribute' in expression:
            return json.dumps([OWN, OTHER])
        if 'currentSrc' in expression:
            link.selectors.append(expression)
            return 'https://example.invalid/image' if any(x in expression for x in ready) else None
        return {}
    link.evaluate = evaluate
    attempt = {}
    outcome = await FlowBrowserBackend(None, tmp_path, timeout_s=0.2)._correlate_new_result(link, set(), time.time(), attempt)
    assert outcome['media_id'] == expected
    assert attempt['additional_candidates'] == 1
    assert attempt['readiness_transitions'] == 1


def test_multiple_responses_dedupe_and_malformed_count():
    link = WebSocketCdpLink(Socket())
    for key, body in [('a', reply(payload(OWN))), ('b', '{'), ('c', reply(payload(OWN)) + reply(payload(OTHER)))]:
        link._capture_requests[key] = {'buffer': body.encode(), 'chunks': [], 'response_seen': True}
    assert link.create_capture_result() == ('identified', [OWN, OTHER])
    diag = link.create_capture_diagnostics()
    assert diag['responses_seen'] == 3
    assert diag['parse_failure_reasons']['invalid_frame'] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('ids', [[OWN], [OWN, OTHER]])
async def test_scoped_identity_wins_over_grid(tmp_path, ids):
    link = Tiles(('identified', OWN), ids)
    backend = FlowBrowserBackend(None, tmp_path, timeout_s=0.1)
    attempt = {}
    outcome = await backend._correlate_new_result(link, set(), time.time(), attempt)
    assert attempt['attribution_confidence'] == 'scoped'
    assert outcome['kind'] == 'succeeded' and outcome['media_id'] == OWN
    assert OWN in link.selectors[0] and OTHER not in link.selectors[0]


@pytest.mark.asyncio
async def test_pending_capture_falls_back_after_window(tmp_path):
    link = Tiles(('pending', None), [OWN])
    attempt = {}
    start = time.time()
    backend = FlowBrowserBackend(None, tmp_path, timeout_s=0.3, scoped_fallback_window_s=0.02)
    outcome = await backend._correlate_new_result(link, set(), start, attempt)
    assert 0.02 <= time.time() - start < 0.25
    assert outcome['kind'] == 'succeeded'
    assert attempt['attribution_confidence'] == 'low'
    assert attempt['progressive_fallback'] is True


@pytest.mark.asyncio
async def test_fallback_without_confirmable_tile_is_ambiguous(tmp_path):
    link = Tiles(('pending', None), [])
    attempt = {}
    backend = FlowBrowserBackend(None, tmp_path, timeout_s=0.05, scoped_fallback_window_s=0.01)
    outcome = await backend._correlate_new_result(link, set(), time.time(), attempt)
    assert outcome['kind'] == 'ambiguous'
    assert attempt['attribution_confidence'] == 'low'


@pytest.mark.asyncio
async def test_fallback_finds_tile_that_appears_after_fallback(tmp_path, monkeypatch):
    import flow_gateway_independent.flow_driver as driver
    clock = [0.0]
    async def sleep(seconds):
        clock[0] += seconds
    monkeypatch.setattr(driver.time, 'time', lambda: clock[0])
    monkeypatch.setattr(driver.asyncio, 'sleep', sleep)
    link = Tiles(('pending', None), [])
    backend = FlowBrowserBackend(None, tmp_path, timeout_s=10, scoped_fallback_window_s=2)
    async def collect(_):
        return [OWN] if clock[0] >= 6 else []
    monkeypatch.setattr(backend, '_collect_media_ids', collect)
    attempt = {}
    outcome = await backend._correlate_new_result(link, set(), 0, attempt)
    assert clock[0] == 6
    assert outcome['kind'] == 'succeeded' and outcome['media_id'] == OWN
    assert attempt['progressive_fallback'] is True


@pytest.mark.asyncio
async def test_fallback_keeps_polling_after_multiple_tiles(tmp_path, monkeypatch):
    import flow_gateway_independent.flow_driver as driver
    clock = [0.0]
    async def sleep(seconds):
        clock[0] += seconds
    monkeypatch.setattr(driver.time, 'time', lambda: clock[0])
    monkeypatch.setattr(driver.asyncio, 'sleep', sleep)
    link = Tiles(('pending', None), [OWN, OTHER])
    backend = FlowBrowserBackend(None, tmp_path, timeout_s=10, scoped_fallback_window_s=2)
    async def collect(_):
        return [OWN, OTHER] if clock[0] < 6 else [OWN]
    monkeypatch.setattr(backend, '_collect_media_ids', collect)
    attempt = {}
    outcome = await backend._correlate_new_result(link, set(), 0, attempt)
    assert clock[0] == 6
    assert outcome['kind'] == 'succeeded' and outcome['media_id'] == OWN
    assert attempt['progressive_fallback'] is True


@pytest.mark.asyncio
async def test_multiple_fallback_tiles_wait_until_deadline(tmp_path, monkeypatch):
    import flow_gateway_independent.flow_driver as driver
    clock = [0.0]
    async def sleep(seconds):
        clock[0] += seconds
    monkeypatch.setattr(driver.time, 'time', lambda: clock[0])
    monkeypatch.setattr(driver.asyncio, 'sleep', sleep)
    link = Tiles(('pending', None), [OWN, OTHER])
    backend = FlowBrowserBackend(None, tmp_path, timeout_s=10, scoped_fallback_window_s=2)
    outcome = await backend._correlate_new_result(link, set(), 0, {})
    assert clock[0] == 10
    assert outcome['kind'] == 'ambiguous'
    assert outcome['reason'] == 'multiple_unordered_candidates'


@pytest.mark.asyncio
async def test_rejection_is_clean(tmp_path):
    link = Tiles(('refused', None), [])
    outcome = await FlowBrowserBackend(None, tmp_path, timeout_s=0.1)._correlate_new_result(link, set(), time.time())
    assert outcome['kind'] == 'refused'


@pytest.mark.asyncio
@pytest.mark.parametrize('state', [('pending', None), ('identified', OWN)])
async def test_unobserved_or_unready_remains_ambiguous(tmp_path, monkeypatch, state):
    async def pause(_):
        await original_sleep(0.001)
    original_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, 'sleep', pause)
    link = Tiles(state, [OWN], loaded=False)
    outcome = await FlowBrowserBackend(None, tmp_path, timeout_s=0.01)._correlate_new_result(link, set(), time.time())
    assert outcome['kind'] == 'ambiguous'


@pytest.mark.asyncio
async def test_unavailable_capture_uses_fallback(tmp_path):
    link = Tiles(None, [OWN])
    link.create_capture_result = None
    outcome = await FlowBrowserBackend(None, tmp_path, timeout_s=0.1)._correlate_new_result(link, set(), time.time())
    assert outcome['kind'] == 'succeeded' and outcome['media_id'] == OWN
