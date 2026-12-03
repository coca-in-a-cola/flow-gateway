"""Integration test: AC7/AC8, idempotent paid operations over the real MCP SDK transport.

Drives the full real MCP Streamable HTTP client from the official SDK
against a real running HTTPS+bearer-gated gateway, exactly like
``test_mcp_https_bearer_auth.py`` -- nothing about the MCP protocol or
transport is mocked here. The billing side is wired to
``SyntheticBillingBackend`` only; this test does not call, and does not
pretend to call, any real paid upstream (Flow or otherwise).
"""

from __future__ import annotations

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from tests.conftest import RunningBillingGateway, dev_ssl_context


async def _call(session: ClientSession, idempotency_key: str, payload: dict) -> tuple[bool, str]:
    call_result = await session.call_tool(
        "submit_billable_operation",
        {"idempotency_key": idempotency_key, "payload": payload},
    )
    text = next(block.text for block in call_result.content if hasattr(block, "text"))
    return call_result.is_error, text


async def test_real_mcp_client_submits_a_billable_operation_once(
    running_billing_gateway: RunningBillingGateway,
) -> None:
    http_client = httpx2.AsyncClient(
        verify=dev_ssl_context(running_billing_gateway.cert_file),
        headers={"Authorization": f"Bearer {running_billing_gateway.token_value}"},
    )
    url = f"{running_billing_gateway.https_url}{running_billing_gateway.mcp_path}"

    async with streamable_http_client(url, http_client=http_client) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()

            tools = await session.list_tools()
            assert "submit_billable_operation" in {tool.name for tool in tools.tools}

            is_error, text = await _call(session, "mcp-key-1", {"units": 2})
            assert is_error is False
            assert '"idempotent_replay":false' in text.replace(" ", "")
            assert '"status":"succeeded"' in text.replace(" ", "")
            assert running_billing_gateway.backend.charge_count == 1

            # AC7 over the real transport: same key, same payload -> replay, no recharge.
            is_error, text = await _call(session, "mcp-key-1", {"units": 2})
            assert is_error is False
            assert '"idempotent_replay":true' in text.replace(" ", "")
            assert running_billing_gateway.backend.charge_count == 1

            # AC8 over the real transport: same key, different payload -> explicit
            # conflict error surfaced as a real MCP tool-call error, not executed.
            is_error, text = await _call(session, "mcp-key-1", {"units": 999})
            assert is_error is True
            assert "конфликт идемпотентного ключа" in text
            assert running_billing_gateway.backend.charge_count == 1
