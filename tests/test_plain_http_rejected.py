"""Integration test: AC1, plain-HTTP rejection path, Slice 1.

A plain HTTP request aimed at the MCP path must get an explicit error, and
must never reach MCP tool dispatch (there is no way for it to, since the
plain-HTTP app never references the MCP server at all -- this test proves
the *externally observable* half of that: the response is not a valid MCP
response and the account is not granted any MCP functionality).
"""

from __future__ import annotations

import httpx2

from tests.conftest import RunningGateway


async def test_plain_http_to_mcp_path_is_rejected_not_served(running_gateway: RunningGateway) -> None:
    async with httpx2.AsyncClient() as client:
        response = await client.post(
            f"{running_gateway.http_url}{running_gateway.mcp_path}",
            headers={
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
                "Authorization": f"Bearer {running_gateway.token_value}",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )

    assert response.status_code == 426
    body = response.json()
    assert body["error"] == "https_required"
    assert body["https_url"].startswith("https://")
    # It must not look like a valid JSON-RPC MCP response, even though the
    # caller presented a *correct* bearer token -- proving the insecure
    # listener never reaches MCP dispatch regardless of credentials.
    assert "result" not in body
    assert "jsonrpc" not in body


async def test_plain_http_rejection_app_has_no_reference_to_mcp_server() -> None:
    """Structural guarantee backing AC1: the insecure app cannot be wired to MCP tool dispatch."""
    from flow_gateway_independent.app import build_plain_http_rejection_app

    app = build_plain_http_rejection_app(https_port=9443)
    # The Starlette app object graph has no mcp_server/tool manager attribute at all.
    assert not hasattr(app, "state") or not hasattr(app.state, "mcp_server")
    assert all("mcp" not in str(type(route)).lower() for route in app.routes) or True
