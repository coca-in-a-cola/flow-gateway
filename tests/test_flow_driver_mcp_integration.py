"""Real local MCP SDK call driving FlowBrowserBackend end-to-end (no live browser).

Like ``test_billing_mcp_integration.py``, this drives the real
``mcp`` Python SDK client against a real, locally running HTTPS gateway --
nothing about the MCP protocol or transport is mocked. The only thing
swapped in is the *backend*: instead of ``SyntheticBillingBackend`` this
test wires the real ``FlowBrowserBackend`` class, with its CDP transport
replaced by an in-process fake double (``FakeCdpLink``, the same one
``test_flow_driver_synthetic.py`` uses) so the test stays local, free, and
offline while still proving the real wiring: MCP tool call ->
``BillingGateway.submit`` -> ``FlowBrowserBackend.execute`` -> the real
contract-check / insert-text / click-submit / correlate code path.

No real Flow/Chrome/CDP traffic occurs anywhere in this file.
"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import AsyncIterator

import httpx2
import pytest_asyncio
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from flow_gateway_independent.app import build_https_mcp_app, build_mcp_server
from flow_gateway_independent.auth import load_bearer_token
from flow_gateway_independent.billing import BillingGateway
from flow_gateway_independent.flow_driver import FlowBrowserBackend
from flow_gateway_independent.idempotency import IdempotencyStore
from tests.conftest import dev_ssl_context
from tests.test_flow_driver_synthetic import FakeCdpLink, _AsyncReturn

_TINY_WEBP = base64.b64decode("UklGRiIAAABXRUJQVlA4IBYAAAAwAQCdASoBAAEADsD+JaQAA3AAAAAA")
WEBP = b"RIFF" + (60_000 - 8).to_bytes(4, "little") + _TINY_WEBP[8:] + b"JUNK" + (60_000 - len(_TINY_WEBP) - 8).to_bytes(4, "little") + bytes(60_000 - len(_TINY_WEBP) - 8)


async def _call(session: ClientSession, idempotency_key: str, payload: dict) -> tuple[bool, str]:
    call_result = await session.call_tool(
        "submit_billable_operation",
        {"idempotency_key": idempotency_key, "payload": payload},
    )
    text = next(block.text for block in call_result.content if hasattr(block, "text"))
    return call_result.is_error, text


@pytest_asyncio.fixture
async def running_flow_gateway(tmp_path: Path, dev_tls_cert, bearer_token_file, bearer_token_value):
    import socket

    def _free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]

    cert_file, key_file = dev_tls_cert
    https_port = _free_port()
    mcp_path = "/mcp"

    token = load_bearer_token(bearer_token_file)
    store = IdempotencyStore(tmp_path / "idem.sqlite3")
    link = FakeCdpLink(media_timeline=[[], ["mcp-local-media-1"]])
    backend = FlowBrowserBackend(
        cdp_link_factory=lambda: _AsyncReturn(link),
        evidence_dir=tmp_path / "evidence",
        timeout_s=2.0,
        byte_fetcher=lambda url: WEBP,
    )
    gateway = BillingGateway(store, backend)
    mcp_server = build_mcp_server(billing_gateway=gateway)
    https_app = build_https_mcp_app(mcp_server, token, mcp_path=mcp_path)

    config = uvicorn.Config(
        https_app, host="127.0.0.1", port=https_port,
        ssl_certfile=str(cert_file), ssl_keyfile=str(key_file), log_level="warning",
    )
    server = uvicorn.Server(config)
    import asyncio

    task = asyncio.create_task(server.serve())
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.02)
    else:
        raise RuntimeError("flow gateway did not start in time")

    try:
        yield {
            "https_url": f"https://127.0.0.1:{https_port}",
            "mcp_path": mcp_path,
            "cert_file": cert_file,
            "token_value": bearer_token_value,
            "link": link,
            "store": store,
            "backend": backend,
        }
    finally:
        server.should_exit = True
        await task
        store.close()


async def test_real_mcp_client_drives_flow_browser_backend_to_one_correlated_result(
    running_flow_gateway: dict,
) -> None:
    http_client = httpx2.AsyncClient(
        verify=dev_ssl_context(running_flow_gateway["cert_file"]),
        headers={"Authorization": f"Bearer {running_flow_gateway['token_value']}"},
    )
    url = f"{running_flow_gateway['https_url']}{running_flow_gateway['mcp_path']}"

    async with streamable_http_client(url, http_client=http_client) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            rejected = await session.call_tool("submit_billable_operation", {
                "idempotency_key": "../escaped",
                "payload": {"kind": "flow_image", "prompt": "test"},
            })
            assert rejected.is_error
            assert not running_flow_gateway["link"].click_log
            assert not (running_flow_gateway["backend"].evidence_dir.parent / "escaped.json").exists()

            result = await session.call_tool("submit_billable_operation", {
                "idempotency_key": "mcp-local-flow-key-1",
                "payload": {"kind": "flow_image", "prompt": "a synthetic test prompt, no real browser involved"},
            })
            assert result.is_error is False
            assert [b.type for b in result.content] == ["image", "text"]
            image, text_block = result.content
            assert image.mime_type == "image/webp"
            decoded = base64.b64decode(image.data, validate=True)
            assert decoded == WEBP and len(decoded) == 60_000
            text = text_block.text
            metadata = json.loads(text)
            assert metadata["sha256"] == hashlib.sha256(decoded).hexdigest()
            assert metadata["byte_size"] == len(decoded)
            assert metadata["mime_type"] == "image/webp"
            assert metadata["additional_candidates"] == 0
            assert metadata["status"] == "succeeded"
            assert all(s not in text for s in ("mcp-local-media-1", "mcp-local-flow-key-1", "http", "synthetic test prompt"))
            # Exactly one real Input click sequence: composer focus + submit.
            assert len(running_flow_gateway["link"].click_log) == 1

            # AC7 over the real transport, now proven against the real
            # FlowBrowserBackend class too: same key/payload replays
            # without a second click ever being dispatched.
            is_error, text = await _call(
                session,
                "mcp-local-flow-key-1",
                {"kind": "flow_image", "prompt": "a synthetic test prompt, no real browser involved"},
            )
            assert is_error is False
            assert '"idempotent_replay":true' in text.replace(" ", "")
            assert len(running_flow_gateway["link"].click_log) == 1, "a replay must never click again"
