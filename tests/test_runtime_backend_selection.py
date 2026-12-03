"""Targeted tests for the ``--backend`` paid-operation wiring in ``runtime.py``.

This is the smallest missing piece between the already-tested
``FlowBrowserBackend`` (``tests/test_flow_driver_synthetic.py``,
``tests/test_flow_driver_mcp_integration.py``) and an actual deployed
gateway process: *something* has to choose which backend
``submit_billable_operation`` is wired to when the real ``mcp`` SDK client
talks to the real runtime entrypoint, and until now ``runtime.py`` never
passed a ``billing_gateway`` to ``build_mcp_server`` at all.

No network, no sqlite I/O beyond a throwaway ``tmp_path`` file, no real CDP
link is ever opened here -- these are pure wiring/validation tests.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from flow_gateway_independent.billing import BillingGateway, SyntheticBillingBackend
from flow_gateway_independent.flow_driver import FlowBrowserBackend
from flow_gateway_independent.runtime import (
    RuntimeOptions,
    build_billing_gateway,
    validate_backend_options,
)


def _base_opts(tmp_path: Path, **overrides: object) -> RuntimeOptions:
    base: dict[str, object] = dict(
        host="127.0.0.1",
        https_port=0,
        http_port=0,
        tls_certfile=str(tmp_path / "unused.crt"),
        tls_keyfile=str(tmp_path / "unused.key"),
        bearer_token_file=str(tmp_path / "unused-token.txt"),
    )
    base.update(overrides)
    return RuntimeOptions(**base)  # type: ignore[arg-type]


def test_default_backend_is_none_and_registers_no_billing_gateway(tmp_path: Path) -> None:
    """Every prior checkpoint's behavior (no --backend flag at all) is unchanged."""
    opts = _base_opts(tmp_path)
    assert opts.backend == "none"
    assert build_billing_gateway(opts) is None


def test_synthetic_backend_requires_idempotency_db(tmp_path: Path) -> None:
    opts = _base_opts(tmp_path, backend="synthetic")
    with pytest.raises(ValueError, match="--idempotency-db"):
        validate_backend_options(opts)
    with pytest.raises(ValueError, match="--idempotency-db"):
        build_billing_gateway(opts)


def test_synthetic_backend_wires_billing_gateway_to_synthetic_backend(tmp_path: Path) -> None:
    opts = _base_opts(tmp_path, backend="synthetic", idempotency_db=str(tmp_path / "idem.sqlite3"))
    validate_backend_options(opts)  # must not raise

    gateway = build_billing_gateway(opts)
    assert isinstance(gateway, BillingGateway)
    assert isinstance(gateway._backend, SyntheticBillingBackend)

    # And it actually works end to end through the real BillingGateway/
    # IdempotencyStore seam (AC7: same key replays without re-executing).
    first = gateway.submit("rt-key-1", {"op": "noop"})
    assert first["status"] == "succeeded"
    second = gateway.submit("rt-key-1", {"op": "noop"})
    assert second["idempotent_replay"] is True


@pytest.mark.parametrize(
    "missing_field",
    ["flow_debug_port", "flow_project_url", "flow_evidence_dir"],
)
def test_flow_browser_backend_requires_all_three_flow_specific_flags(tmp_path: Path, missing_field: str) -> None:
    all_required = dict(
        backend="flow_browser",
        idempotency_db=str(tmp_path / "idem.sqlite3"),
        flow_debug_port=9222,
        flow_project_url="https://flow.google.com/project/does-not-matter",
        flow_evidence_dir=str(tmp_path / "evidence"),
    )
    all_required[missing_field] = None
    opts = _base_opts(tmp_path, **all_required)
    with pytest.raises(ValueError, match="flow_browser requires"):
        validate_backend_options(opts)
    with pytest.raises(ValueError, match="flow_browser requires"):
        build_billing_gateway(opts)


def test_flow_browser_backend_wires_billing_gateway_to_real_flow_browser_backend_class(tmp_path: Path) -> None:
    """Proves the wiring reaches the real ``FlowBrowserBackend`` class with
    the right evidence dir/timeout -- never opens a socket, never starts a
    Chrome tab, never touches a real idempotency guarantee.
    """
    evidence_dir = tmp_path / "evidence"
    opts = _base_opts(
        tmp_path,
        backend="flow_browser",
        idempotency_db=str(tmp_path / "idem.sqlite3"),
        flow_debug_port=9222,
        flow_project_url="https://flow.google.com/project/does-not-matter",
        flow_evidence_dir=str(evidence_dir),
        flow_timeout_s=123.0,
    )
    gateway = build_billing_gateway(opts)
    assert isinstance(gateway, BillingGateway)
    backend = gateway._backend
    assert isinstance(backend, FlowBrowserBackend)
    assert backend.evidence_dir == evidence_dir
    assert backend.timeout_s == 123.0


def test_flow_browser_cdp_link_factory_calls_open_tab_with_configured_port_and_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The factory closure must call ``WebSocketCdpLink.open_tab`` with
    *exactly* the configured debug port/project URL -- the one real-world
    wiring detail that would otherwise only be discovered live. Patches
    ``open_tab`` itself so this still never opens a real socket.
    """
    import flow_gateway_independent.runtime as runtime_module

    captured: dict[str, object] = {}

    async def _fake_open_tab(debug_port: int, url: str, **kwargs: object) -> str:
        captured["debug_port"] = debug_port
        captured["url"] = url
        return "fake-link"

    monkeypatch.setattr(runtime_module.WebSocketCdpLink, "open_tab", _fake_open_tab)

    opts = _base_opts(
        tmp_path,
        backend="flow_browser",
        idempotency_db=str(tmp_path / "idem.sqlite3"),
        flow_debug_port=9319,
        flow_project_url="https://flow.google.com/project/does-not-matter",
        flow_evidence_dir=str(tmp_path / "evidence"),
    )
    gateway = build_billing_gateway(opts)
    assert isinstance(gateway, BillingGateway)
    backend = gateway._backend
    assert isinstance(backend, FlowBrowserBackend)

    import asyncio

    link = asyncio.run(backend.cdp_link_factory())
    assert link == "fake-link"
    assert captured == {"debug_port": 9319, "url": "https://flow.google.com/project/does-not-matter"}


def test_unknown_backend_choice_is_rejected_by_cli_parsing() -> None:
    from flow_gateway_independent.runtime import _parse_args

    with pytest.raises(SystemExit):
        _parse_args(
            [
                "--https-port", "0",
                "--http-port", "0",
                "--tls-certfile", "/dev/null",
                "--tls-keyfile", "/dev/null",
                "--bearer-token-file", "/dev/null",
                "--backend", "not-a-real-backend",
            ]
        )
