import json
import logging
import os
from pathlib import Path

import pytest

from flow_gateway_independent.flow_driver import FlowBrowserBackend


def test_ambiguous_diagnostics_are_opaque_private_and_exclusive(tmp_path, monkeypatch):
    backend = FlowBrowserBackend(cdp_link_factory=None, evidence_dir=tmp_path / 'evidence')
    monkeypatch.setattr('secrets.token_hex', lambda n: 'a' * (n * 2))
    target = tmp_path / 'evidence' / 'diagnostics'
    target.mkdir(parents=True)
    escaped = tmp_path / 'escaped.json'
    backend._write_ambiguous_diagnostics(None, '../escaped', baseline_media_count=1,
                                         composer_focus_attempts=1, submitted_at=1, detail='https://secret/media')
    assert not escaped.exists()
    paths = list(target.glob('*.json'))
    assert len(paths) == 1
    assert '../escaped' not in paths[0].name
    assert 'https://' not in paths[0].read_text()
    assert paths[0].stat().st_mode & 0o777 == 0o600
    paths[0].unlink()
    victim = tmp_path / 'victim'
    victim.write_text('safe')
    paths[0].symlink_to(victim)
    backend._write_ambiguous_diagnostics(None, '../escaped', baseline_media_count=1,
                                         composer_focus_attempts=1, submitted_at=1, detail='secret')
    assert victim.read_text() == 'safe'


def test_attempt_writer_rejects_untrusted_diagnostic_strings(tmp_path):
    backend = FlowBrowserBackend(cdp_link_factory=None, evidence_dir=tmp_path)
    backend._write_attempt_diagnostics({
        'idempotency_key': 'caller-secret-key',
        'network_sample': [{'url': 'https://secret-host/media-secret-id'}],
        'create_capture': {'unexpected': 'http://secret-host'},
        'submit_dispatched': True,
    })
    path = next((tmp_path / 'diagnostics').glob('*.json'))
    serialized = path.read_text() + path.name
    for secret in ('http://', 'https://', 'caller-secret-key', 'media-secret-id'):
        assert secret not in serialized
    assert json.loads(path.read_text())['submit_dispatched'] is True
