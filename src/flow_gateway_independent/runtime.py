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

## Paid-operation backend selection (``--backend``)

By default (``--backend none``, unchanged from every prior checkpoint)
``submit_billable_operation`` is not even registered -- ``build_mcp_server``
is called with no ``billing_gateway`` and only the side-effect-free ``ping``
tool exists. This preserves every existing deployment/test's behavior.

Opting a real deployment into the idempotent paid-operation tool requires
an explicit ``--backend {synthetic,flow_browser}`` plus ``--idempotency-db``
(spec AC9: the idempotency mapping is a real SQLite file). ``synthetic``
wires the in-process ``SyntheticBillingBackend`` test double (never calls
anything real). ``flow_browser`` wires the real, CDP-driven
``FlowBrowserBackend`` (``flow_driver.py``) and additionally requires
``--flow-debug-port``, ``--flow-project-url`` and ``--flow-evidence-dir`` --
the three pieces of real-world state (which Chrome DevTools Protocol port,
which Flow project page, where signed/hashed result bytes are written,
0600, never inside the git repo) that cannot have a safe default. Nothing
about the idempotency/conflict/concurrency guarantees in ``billing.py`` or
``idempotency.py`` changes for either backend choice.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import logging
from pathlib import Path

import uvicorn

from flow_gateway_independent.app import (
    DEFAULT_MCP_PATH,
    build_https_mcp_app,
    build_mcp_server,
    build_plain_http_rejection_app,
)
from flow_gateway_independent.auth import load_bearer_token
from flow_gateway_independent.billing import BillingGateway, PaidBackend, SyntheticBillingBackend
from flow_gateway_independent.client_registry import ClientRegistry
from flow_gateway_independent.flow_driver import FlowBrowserBackend, WebSocketCdpLink
from flow_gateway_independent.idempotency import IdempotencyStore

#: Valid values for ``--backend``. ``"none"`` is the pre-existing behavior
#: (no billing tool registered at all) and stays the default.
BACKEND_CHOICES = ("none", "synthetic", "flow_browser")


@dataclasses.dataclass(frozen=True)
class RuntimeOptions:
    host: str
    https_port: int
    http_port: int
    tls_certfile: str
    tls_keyfile: str
    bearer_token_file: str
    mcp_path: str = DEFAULT_MCP_PATH
    backend: str = "none"
    idempotency_db: str | None = None
    flow_debug_port: int | None = None
    flow_project_url: str | None = None
    flow_evidence_dir: str | None = None
    flow_timeout_s: float = 90.0
    client_registry_file: str | None = None


def validate_backend_options(opts: RuntimeOptions) -> None:
    """Raise ``ValueError`` if ``opts.backend`` is missing a required,
    no-safe-default field. Pure (no sqlite file, no socket) so it is cheap
    to call eagerly at CLI-parse time, before anything starts listening.
    """
    if opts.backend == "none":
        return
    if opts.backend not in BACKEND_CHOICES:
        raise ValueError(f"--backend must be one of {BACKEND_CHOICES}, got {opts.backend!r}")
    if not opts.idempotency_db:
        raise ValueError(f"--backend {opts.backend} requires --idempotency-db (spec AC9: a real SQLite file)")
    if opts.backend == "flow_browser":
        missing = [
            flag
            for flag, value in (
                ("--flow-debug-port", opts.flow_debug_port),
                ("--flow-project-url", opts.flow_project_url),
                ("--flow-evidence-dir", opts.flow_evidence_dir),
            )
            if not value
        ]
        if missing:
            raise ValueError(f"--backend flow_browser requires {', '.join(missing)}")


def build_billing_gateway(opts: RuntimeOptions) -> BillingGateway | None:
    """Build the ``BillingGateway`` named by ``opts.backend``, or ``None``.

    Raises ``ValueError`` (see ``validate_backend_options``) when a chosen
    backend is missing a required field -- never silently defaults a real
    Chrome debug port, project URL or evidence directory.
    """
    validate_backend_options(opts)
    if opts.backend == "none":
        return None

    assert opts.idempotency_db  # validated above
    store = IdempotencyStore(opts.idempotency_db)
    backend: PaidBackend
    if opts.backend == "synthetic":
        backend = SyntheticBillingBackend()
    else:
        # Validated non-None/non-empty by validate_backend_options above.
        debug_port: int = opts.flow_debug_port  # type: ignore[assignment]
        project_url: str = opts.flow_project_url  # type: ignore[assignment]
        evidence_dir: str = opts.flow_evidence_dir  # type: ignore[assignment]

        async def _open_tab() -> WebSocketCdpLink:
            return await WebSocketCdpLink.open_tab(debug_port, project_url)

        backend = FlowBrowserBackend(
            cdp_link_factory=_open_tab,
            evidence_dir=Path(evidence_dir),
            timeout_s=opts.flow_timeout_s,
        )
    return BillingGateway(store, backend)


def _build_servers(opts: RuntimeOptions) -> tuple[uvicorn.Server, uvicorn.Server]:
    token = load_bearer_token(opts.bearer_token_file)
    mcp_server = build_mcp_server(billing_gateway=build_billing_gateway(opts))

    registry = ClientRegistry(opts.client_registry_file) if opts.client_registry_file else None
    https_app = build_https_mcp_app(mcp_server, token, mcp_path=opts.mcp_path, registry=registry)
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
    parser.add_argument("--client-registry-file", default=None, help="Operator-configured client registry path.")
    parser.add_argument("--mcp-path", default=DEFAULT_MCP_PATH)
    parser.add_argument(
        "--backend",
        choices=BACKEND_CHOICES,
        default="none",
        help="Paid-operation backend to wire behind submit_billable_operation (default: none -- tool not registered).",
    )
    parser.add_argument("--idempotency-db", default=None, help="Required for --backend synthetic|flow_browser.")
    parser.add_argument("--flow-debug-port", type=int, default=None, help="Required for --backend flow_browser.")
    parser.add_argument("--flow-project-url", default=None, help="Required for --backend flow_browser.")
    parser.add_argument("--flow-evidence-dir", default=None, help="Required for --backend flow_browser.")
    parser.add_argument("--flow-timeout-s", type=float, default=90.0)
    args = parser.parse_args(argv)
    opts = RuntimeOptions(
        host=args.host,
        https_port=args.https_port,
        http_port=args.http_port,
        tls_certfile=str(Path(args.tls_certfile)),
        tls_keyfile=str(Path(args.tls_keyfile)),
        bearer_token_file=str(Path(args.bearer_token_file)),
        client_registry_file=str(Path(args.client_registry_file).absolute()) if args.client_registry_file else None,
        mcp_path=args.mcp_path,
        backend=args.backend,
        idempotency_db=args.idempotency_db,
        flow_debug_port=args.flow_debug_port,
        flow_project_url=args.flow_project_url,
        flow_evidence_dir=args.flow_evidence_dir,
        flow_timeout_s=args.flow_timeout_s,
    )
    try:
        # Validate eagerly at parse time (clear CLI usage error, process
        # never starts listening) rather than failing later inside serve().
        validate_backend_options(opts)
    except ValueError as exc:
        parser.error(str(exc))
    return opts


def main(argv: list[str] | None = None) -> None:
    # Root-logger INFO so flow_driver.py's operational milestones (contract
    # check, baseline count, submit dispatch, poll heartbeats, final
    # outcome) actually reach stderr -- captured by the systemd journal --
    # instead of being silently dropped by Python's WARNING-level default.
    # uvicorn configures its own "uvicorn.*" logger handlers separately
    # (via its Config(log_level=...) below) and does not touch the root
    # logger, so this call is what makes this module's own logger emit at
    # all in production; idempotent to call more than once (e.g. tests).
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    opts = _parse_args(argv)
    asyncio.run(serve(opts))


if __name__ == "__main__":
    main()
