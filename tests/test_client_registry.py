import os
import stat

import pytest

from flow_gateway_independent.client_registry import ClientRegistry


def test_create_once_and_resolve_without_disclosing_token(tmp_path):
    path = tmp_path / "clients.json"
    registry = ClientRegistry(path)
    token = registry.create("alpha", day_limit=2, month_limit=4)
    assert token and token not in path.read_text()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert registry.create("alpha", day_limit=5, month_limit=5) is None
    assert registry.resolve(token)["id"] == "alpha"
    assert registry.resolve("not-a-token") is None
    assert token not in repr(registry.list_clients())
    assert "token_hash" not in repr(registry.list_clients())


def test_disable_enable_and_permanent_revoke(tmp_path):
    registry = ClientRegistry(tmp_path / "clients.json")
    token = registry.create("alpha", day_limit=1, month_limit=2)
    registry.update("alpha", enabled=False)
    assert registry.resolve(token) is None
    registry.update("alpha", enabled=True)
    assert registry.resolve(token) is not None
    registry.update("alpha", revoked=True)
    registry.update("alpha", revoked=True)
    assert registry.resolve(token) is None
    with pytest.raises(ValueError):
        registry.update("alpha", enabled=True)


def test_interrupted_replace_preserves_previous_registry(tmp_path, monkeypatch):
    path = tmp_path / "clients.json"
    registry = ClientRegistry(path)
    token = registry.create("alpha", day_limit=1, month_limit=2)
    before = path.read_bytes()
    def fail_replace(*args):
        raise OSError("simulated interruption")
    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError):
        registry.update("alpha", day_limit=7)
    assert path.read_bytes() == before
    assert registry.resolve(token)["day_limit"] == 1
    assert not list(tmp_path.glob(".clients-*"))
