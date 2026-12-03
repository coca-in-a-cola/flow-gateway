"""ASGI applications for Slice 1 of the independent Flow Gateway.

Two separate ASGI apps are built, deliberately kept apart so that an
insecure port can *never* reach MCP machinery (spec section 2.A / AC1):

- ``build_https_mcp_app``: the real MCP Streamable HTTP app (from the
  official ``mcp`` SDK), wrapped with a bearer-auth gate that reads the
  gateway's own API key from an owner-only file (spec section 2.A / AC2).
  This app is only ever meant to be served behind TLS.
- ``build_plain_http_rejection_app``: a tiny ASGI app with *no* access to
  the MCP server or its tools. It answers every request -- including ones
  aimed at the MCP path -- with an explicit "upgrade required" error and a
  pointer to the HTTPS endpoint. It never parses or forwards an MCP
  payload.

No fake/mocked MCP behavior is used anywhere here: tool dispatch is the
real ``mcp.server.mcpserver.MCPServer`` / Streamable HTTP transport from the
official SDK.
"""

from __future__ import annotations

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from mcp.server.mcpserver import MCPServer

from flow_gateway_independent.auth import GatewayBearerToken

#: Default Streamable HTTP mount path for the gateway's MCP endpoint.
DEFAULT_MCP_PATH = "/mcp"


def build_mcp_server(name: str = "flow-gateway-independent") -> MCPServer:
    """Build the real MCP server instance for Slice 1.

    Slice 1 only has to prove the transport/auth/config skeleton (spec
    section 6), so the only tool exposed is a trivial, side-effect-free
    ``ping`` -- there is no billing, idempotency, or browser automation
    wired in yet (explicitly out of scope per spec section 4/6).
    """
    server: MCPServer = MCPServer(name=name, version="0.1.0")

    @server.tool()
    def ping() -> str:
        """Trivial liveness probe tool used only to prove the real MCP transport works end to end."""
        return "pong"

    return server


class _BearerGateASGIMiddleware:
    """Pure ASGI middleware enforcing the gateway bearer token.

    Implemented as a raw ASGI callable (not Starlette's
    ``BaseHTTPMiddleware``) so that the Streamable HTTP transport's
    streaming (SSE) responses are never buffered or rewritten by this
    layer -- it only ever short-circuits unauthenticated requests before
    they reach the MCP app, and otherwise passes the connection through
    untouched (spec section 2.A: "Каждый запрос ... требует собственной
    аутентификации шлюза").
    """

    def __init__(self, app: ASGIApp, token: GatewayBearerToken) -> None:
        self._app = app
        self._token = token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        headers = dict(scope.get("headers") or [])
        raw_auth = headers.get(b"authorization", b"").decode("latin-1")
        presented = raw_auth[len("Bearer "):] if raw_auth.startswith("Bearer ") else None

        if not self._token.matches(presented):
            response = JSONResponse(
                status_code=401,
                content={
                    "error": "unauthorized",
                    "message": "Missing or invalid gateway bearer token",
                },
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return

        await self._app(scope, receive, send)


def build_https_mcp_app(
    mcp_server: MCPServer,
    token: GatewayBearerToken,
    *,
    mcp_path: str = DEFAULT_MCP_PATH,
) -> ASGIApp:
    """Build the ASGI app meant to be served only over TLS.

    Wraps the real Streamable HTTP app from the SDK with the bearer gate.
    """
    inner = mcp_server.streamable_http_app(streamable_http_path=mcp_path)
    return _BearerGateASGIMiddleware(inner, token)


def build_plain_http_rejection_app(*, https_port: int, mcp_path: str = DEFAULT_MCP_PATH) -> Starlette:
    """Build the ASGI app for the insecure (plain HTTP) listener.

    This app holds no reference to the MCP server and cannot dispatch MCP
    payloads under any input. Every request -- any path, any method --
    gets an explicit 426 with a pointer to the HTTPS endpoint, matching
    spec AC1 ("явная ошибка/редирект на HTTPS, но без приёма MCP-полезной
    нагрузки по HTTP").
    """

    async def reject(request: Request) -> Response:
        https_url = request.url.replace(scheme="https", port=https_port)
        return JSONResponse(
            status_code=426,
            content={
                "error": "https_required",
                "message": "Plain HTTP is not served for the MCP gateway; use HTTPS.",
                "https_url": str(https_url),
            },
            headers={"Upgrade": "TLS/1.2, HTTP/1.1", "Location": str(https_url)},
        )

    routes = [Route("/{path:path}", reject, methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])]
    return Starlette(routes=routes)
