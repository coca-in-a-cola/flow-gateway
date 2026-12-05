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

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, ImageContent, TextContent

from flow_gateway_independent.auth import GatewayBearerToken
from flow_gateway_independent.billing import AmbiguousBackendOutcomeError, BillingGateway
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
        def submit_billable_operation(idempotency_key: str, payload: dict[str, Any]) -> Any:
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
                submission = billing_gateway.submit(idempotency_key, payload)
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
