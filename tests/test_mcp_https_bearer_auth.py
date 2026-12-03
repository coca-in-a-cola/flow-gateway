"""Integration test: AC1 (HTTPS-only) and AC2 (gateway bearer auth), Slice 1.

Uses a real running uvicorn HTTPS server and the official ``mcp`` SDK
client transport -- no mocked transport, no mocked MCP protocol.
"""

from __future__ import annotations

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from tests.conftest import RunningGateway, dev_ssl_context


async def test_mcp_request_without_token_is_rejected_with_401(running_gateway: RunningGateway) -> None:
    """AC2: a request to the MCP endpoint without a correct gateway key gets 401, not functionality."""
    async with httpx2.AsyncClient(verify=dev_ssl_context(running_gateway.cert_file)) as client:
        response = await client.post(
            f"{running_gateway.https_url}{running_gateway.mcp_path}",
            headers={"Accept": "application/json, text/event-stream", "Content-Type": "application/json"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
    assert response.status_code == 401
    body = response.json()
    assert body["error"] == "unauthorized"


async def test_mcp_request_with_wrong_token_is_rejected_with_401(running_gateway: RunningGateway) -> None:
    """AC2: a wrong bearer token is rejected the same way as a missing one."""
    async with httpx2.AsyncClient(verify=dev_ssl_context(running_gateway.cert_file)) as client:
        response = await client.post(
            f"{running_gateway.https_url}{running_gateway.mcp_path}",
            headers={
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
                "Authorization": "Bearer definitely-not-the-real-token",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
    assert response.status_code == 401


async def test_mcp_session_with_valid_token_completes_a_real_tool_call(running_gateway: RunningGateway) -> None:
    """AC1 + AC2 (positive path): a correctly authenticated client over HTTPS gets real MCP service.

    Drives the full real MCP Streamable HTTP client transport from the
    official SDK: initialize, list tools, call the `ping` tool, and check
    the real response payload.
    """
    http_client = httpx2.AsyncClient(
        verify=dev_ssl_context(running_gateway.cert_file),
        headers={"Authorization": f"Bearer {running_gateway.token_value}"},
    )
    url = f"{running_gateway.https_url}{running_gateway.mcp_path}"

    async with streamable_http_client(url, http_client=http_client) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            init_result = await session.initialize()
            assert init_result.server_info.name == "flow-gateway-independent"

            tools = await session.list_tools()
            tool_names = {tool.name for tool in tools.tools}
            assert "ping" in tool_names

            call_result = await session.call_tool("ping", {})
            assert not call_result.is_error
            texts = [block.text for block in call_result.content if hasattr(block, "text")]
            assert "pong" in texts
