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

import asyncio
import base64
import hashlib
import json
import logging
import re
from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecurityMiddleware, TransportSecuritySettings, DEFAULT_MAX_REQUEST_BODY_SIZE
from mcp.types import CallToolResult, ImageContent, TextContent

from flow_gateway_independent.auth import GatewayBearerToken
from flow_gateway_independent.billing import AmbiguousBackendOutcomeError, BillingGateway
from flow_gateway_independent.client_registry import ClientRegistry
from flow_gateway_independent.idempotency import IdempotencyError
from flow_gateway_independent.flow_driver import MAX_IMAGE_BYTES

#: Default Streamable HTTP mount path for the gateway's MCP endpoint.
DEFAULT_MCP_PATH = "/mcp"


def _image_response(submission: dict[str, Any]) -> CallToolResult:
    evidence = submission["result"]
    reason = None
    data = b""
    if evidence["evidence_bytes"] > MAX_IMAGE_BYTES:
        reason = "size_limit_exceeded"
    else:
        try:
            with Path(evidence["evidence_path"]).open("rb") as image:
                data = image.read(MAX_IMAGE_BYTES + 1)
            if len(data) > MAX_IMAGE_BYTES:
                reason = "size_limit_exceeded"
            elif len(data) != evidence["evidence_bytes"] or hashlib.sha256(data).hexdigest() != evidence["evidence_sha256"]:
                reason = "evidence_mismatch"
        except OSError:
            reason = "evidence_unavailable"
    metadata = {
        "status": submission["status"],
        "idempotent_replay": submission["idempotent_replay"],
        "sha256": evidence["evidence_sha256"],
        "byte_size": evidence["evidence_bytes"],
        "mime_type": evidence.get("evidence_mime_type", "image/webp"),
        "additional_candidates": evidence.get("additional_candidates", 0),
    }
    content = []
    if reason:
        metadata["image_omitted"] = reason
        logging.getLogger(__name__).warning("MCP image omitted: %s", reason)
    else:
        content.append(ImageContent(type="image", data=base64.b64encode(data).decode("ascii"), mimeType=metadata["mime_type"]))
    content.append(TextContent(type="text", text=json.dumps(metadata, separators=(",", ":"))))
    return CallToolResult(content=content)


def build_mcp_server(
    name: str = "flow-gateway-independent",
    *,
    billing_gateway: BillingGateway | None = None,
) -> MCPServer:
    """Build the real MCP server instance.

    ``ping`` is a trivial, side-effect-free liveness probe proving the
    real MCP transport works end to end (spec section 6, Slice 1).

    When ``billing_gateway`` is supplied, this also registers
    ``submit_billable_operation`` -- the MCP-facing surface for spec
    section 2.D / AC7-AC9 (idempotent paid operations). This tool NEVER
    performs real Flow generation or any other real paid action: the
    gateway passed in is wired to a synthetic backend only (see
    ``billing.py``). Real browser-driven Flow automation remains
    unimplemented and out of scope for this slice.
    """
    server: MCPServer = MCPServer(name=name, version="0.1.0")

    @server.tool()
    def ping() -> str:
        """Trivial liveness probe tool used only to prove the real MCP transport works end to end."""
        return "pong"

    if billing_gateway is not None:
        @server.tool(structured_output=False)
        def submit_billable_operation(idempotency_key: str, payload: dict[str, Any], ctx: Context) -> Any:
            """Submit a metered (paid) operation exactly once per idempotency key.

            Same key + same payload replays the prior terminal result
            without re-executing. Same key + a different payload is
            rejected as an idempotency-key conflict. A concurrent
            in-flight claim, or a durable UNKNOWN outcome left by a prior
            ambiguous submission, is rejected rather than retried
            automatically -- see docs/behavioral_spec.txt section 2.D.
            """
            if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", idempotency_key):
                raise ToolError("invalid idempotency key")
            try:
                request = ctx.request_context.request
                budget = request.scope.get("flow_gateway_principal") if request is not None else None
                submission = billing_gateway.submit(idempotency_key, payload, budget=budget)
                if payload.get("kind") == "flow_image" and submission["status"] == "succeeded":
                    return _image_response(submission)
                return submission
            except (IdempotencyError, AmbiguousBackendOutcomeError) as exc:
                # These are anticipated, deliberate refusals (conflict /
                # in-progress / durable-unknown / ambiguous-backend), not
                # a crash -- re-raised as ToolError so the real message
                # text (e.g. the exact "конфликт идемпотентного ключа"
                # phrase) reaches the MCP client's is_error result,
                # instead of the SDK's generic crash message.
                raise ToolError(str(exc)) from exc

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

    def __init__(self, app: ASGIApp, token: GatewayBearerToken,
                 registry: ClientRegistry | None, mcp_path: str) -> None:
        self._app = app
        self._token = token
        self._registry = registry
        self._mcp_path = mcp_path
        self._security = TransportSecurityMiddleware(TransportSecuritySettings(
            allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"],
            allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"],
        ))
        # Probe at startup; a broken registry must not prevent owner access.
        if registry is not None:
            try:
                registry.list_clients()
            except (OSError, ValueError, UnicodeError, KeyError, TypeError):
                pass

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        headers = dict(scope.get("headers") or [])
        raw_auth = headers.get(b"authorization", b"").decode("latin-1")
        presented = raw_auth[len("Bearer "):] if raw_auth.startswith("Bearer ") else None

        owner = self._token.matches(presented)
        principal = None
        if not owner and presented and self._registry is not None and scope.get("path") == self._mcp_path:
            try:
                # Read on every request under the registry's lock. Atomic replacement
                # makes revocation visible immediately without a stale cache window.
                principal = await asyncio.to_thread(self._registry.resolve, presented)
            except (OSError, ValueError, UnicodeError, KeyError, TypeError):
                pass  # fail closed without logging credentials or file contents
        if not owner and principal is None:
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

        # Only the trusted bearer gate can supply this request-scoped identity.
        scope["flow_gateway_principal"] = principal
        if principal is not None and scope.get("method") == "POST":
            security_error = await self._security.validate_request(Request(scope, receive), is_post=True)
            if security_error is not None:
                await security_error(scope, receive, send)
                return
            chunks = []
            size = 0
            while True:
                message = await receive()
                if message["type"] != "http.request":
                    return
                chunk = message.get("body", b"")
                size += len(chunk)
                if size > DEFAULT_MAX_REQUEST_BODY_SIZE:
                    await JSONResponse({"error": "request_too_large"}, status_code=413)(scope, receive, send)
                    return
                chunks.append(chunk)
                if not message.get("more_body", False):
                    break
            body = b"".join(chunks)
            try:
                request = json.loads(body)
            except (ValueError, UnicodeError, RecursionError):
                request = None
            # Only a single JSON-RPC object is accepted for clients; never
            # permit a batch or malformed envelope to bypass authorization.
            if not isinstance(request, dict):
                await JSONResponse({"error": "invalid_request"}, status_code=400)(scope, receive, send)
                return
            if request.get("method") == "tools/call":
                params = request.get("params")
                name = params.get("name") if isinstance(params, dict) else None
                if not isinstance(name, str) or name not in principal["allowed_tools"]:
                    await JSONResponse({"error": "tool_not_allowed"}, status_code=403)(scope, receive, send)
                    return
            sent = False
            original_receive = receive
            async def replay() -> dict:
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return await original_receive()
            receive = replay
        await self._app(scope, receive, send)


def build_https_mcp_app(
    mcp_server: MCPServer,
    token: GatewayBearerToken,
    *,
    mcp_path: str = DEFAULT_MCP_PATH,
    registry: ClientRegistry | None = None,
) -> ASGIApp:
    """Build the ASGI app meant to be served only over TLS.

    Wraps the real Streamable HTTP app from the SDK with the bearer gate.
    """
    inner = mcp_server.streamable_http_app(streamable_http_path=mcp_path)
    return _BearerGateASGIMiddleware(inner, token, registry, mcp_path)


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
