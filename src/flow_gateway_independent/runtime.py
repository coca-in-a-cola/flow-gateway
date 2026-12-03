"""Slice-1 runtime entrypoint: run the HTTPS MCP app and the plain-HTTP rejector.

Behavioral source: docs/behavioral_spec.txt section 2.A / AC1.

This module wires real TLS termination *inside the process* via uvicorn's
own ``ssl_certfile``/``ssl_keyfile`` support -- it does not pretend to
terminate TLS and does not fake certificate validation. For local
development the cert may be self-signed (spec section 6, Slice 1 explicitly
allows this); production deployment is expected to supply a certificate
from a real CA or an external TLS-terminating reverse proxy in front of
this same bind address (spec section 4, F6), which is not implemented here.

Both listeners are bound to 127.0.0.1 by default: this is a localhost
TLS-termination configuration, not a public-internet exposed service.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
from pathlib import Path

import uvicorn

from flow_gateway_independent.app import (
    DEFAULT_MCP_PATH,
    build_https_mcp_app,
    build_mcp_server,
    build_plain_http_rejection_app,
)
from flow_gateway_independent.auth import load_bearer_token


@dataclasses.dataclass(frozen=True)
class RuntimeOptions:
    host: str
    https_port: int
    http_port: int
    tls_certfile: str
    tls_keyfile: str
    bearer_token_file: str
    mcp_path: str = DEFAULT_MCP_PATH


def _build_servers(opts: RuntimeOptions) -> tuple[uvicorn.Server, uvicorn.Server]:
    token = load_bearer_token(opts.bearer_token_file)
    mcp_server = build_mcp_server()

    https_app = build_https_mcp_app(mcp_server, token, mcp_path=opts.mcp_path)
    https_config = uvicorn.Config(
        https_app,
        host=opts.host,
        port=opts.https_port,
        ssl_certfile=opts.tls_certfile,
        ssl_keyfile=opts.tls_keyfile,
        log_level="info",
    )

    http_app = build_plain_http_rejection_app(https_port=opts.https_port, mcp_path=opts.mcp_path)
    http_config = uvicorn.Config(
        http_app,
        host=opts.host,
        port=opts.http_port,
        log_level="info",
    )

    return uvicorn.Server(https_config), uvicorn.Server(http_config)


async def serve(opts: RuntimeOptions) -> None:
    https_server, http_server = _build_servers(opts)
    await asyncio.gather(https_server.serve(), http_server.serve())


def _parse_args(argv: list[str] | None = None) -> RuntimeOptions:
    parser = argparse.ArgumentParser(description="Independent Flow Gateway — Slice 1 runtime")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--https-port", type=int, required=True)
    parser.add_argument("--http-port", type=int, required=True)
    parser.add_argument("--tls-certfile", required=True)
    parser.add_argument("--tls-keyfile", required=True)
    parser.add_argument("--bearer-token-file", required=True)
    parser.add_argument("--mcp-path", default=DEFAULT_MCP_PATH)
    args = parser.parse_args(argv)
    return RuntimeOptions(
        host=args.host,
        https_port=args.https_port,
        http_port=args.http_port,
        tls_certfile=str(Path(args.tls_certfile)),
        tls_keyfile=str(Path(args.tls_keyfile)),
        bearer_token_file=str(Path(args.bearer_token_file)),
        mcp_path=args.mcp_path,
    )


def main(argv: list[str] | None = None) -> None:
    opts = _parse_args(argv)
    asyncio.run(serve(opts))


if __name__ == "__main__":
    main()
