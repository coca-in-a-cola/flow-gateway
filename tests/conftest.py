"""Shared fixtures for the Slice-1 integration tests.

These fixtures build *real* runtime material (a self-signed dev TLS cert
via the project's own ``scripts/gen_dev_cert.sh``, an owner-only bearer
token file, free local ports) and start the actual ASGI apps with
``uvicorn`` -- nothing here is a mock of the MCP transport or the gateway
auth layer. Fake values (the token string itself, the account ids) only
ever exist inside this test fixture scope, per the behavioral spec's rule
that fictitious data is confined to tests.
"""

from __future__ import annotations

import asyncio
import secrets
import socket
import ssl
import subprocess
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest
import pytest_asyncio
import uvicorn

from flow_gateway_independent.app import build_https_mcp_app, build_mcp_server, build_plain_http_rejection_app
from flow_gateway_independent.auth import load_bearer_token
from flow_gateway_independent.billing import BillingGateway, SyntheticBillingBackend
from flow_gateway_independent.idempotency import IdempotencyStore

REPO_ROOT = Path(__file__).resolve().parents[1]
GEN_CERT_SCRIPT = REPO_ROOT / "scripts" / "gen_dev_cert.sh"


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def dev_ssl_context(cert_file: Path) -> ssl.SSLContext:
    """A verifying client SSL context trusting only the test's own dev cert."""
    return ssl.create_default_context(cafile=str(cert_file))


@pytest.fixture(scope="session")
def dev_tls_cert(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """Generate a real, localhost-only self-signed dev cert via the project's own script."""
    out_dir = tmp_path_factory.mktemp("dev-certs")
    result = subprocess.run(
        ["bash", str(GEN_CERT_SCRIPT), str(out_dir)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, f"gen_dev_cert.sh failed: {result.stderr}"
    cert_file = out_dir / "localhost.crt"
    key_file = out_dir / "localhost.key"
    assert cert_file.is_file() and key_file.is_file()
    return cert_file, key_file


@pytest.fixture
def bearer_token_value() -> str:
    """A fake token value -- exists only for the duration of a test."""
    return secrets.token_hex(16)


@pytest.fixture
def bearer_token_file(tmp_path: Path, bearer_token_value: str) -> Path:
    token_path = tmp_path / "gateway-bearer-token.txt"
    token_path.write_text(bearer_token_value + "\n", encoding="utf-8")
    token_path.chmod(0o600)
    return token_path


@dataclass(frozen=True)
class RunningGateway:
    https_url: str
    http_url: str
    mcp_path: str
    cert_file: Path
    token_value: str


@pytest_asyncio.fixture
async def running_gateway(
    dev_tls_cert: tuple[Path, Path],
    bearer_token_file: Path,
    bearer_token_value: str,
) -> AsyncIterator[RunningGateway]:
    """Start the real HTTPS MCP app and the plain-HTTP rejection app on free local ports."""
    cert_file, key_file = dev_tls_cert
    https_port = _free_tcp_port()
    http_port = _free_tcp_port()
    mcp_path = "/mcp"

    token = load_bearer_token(bearer_token_file)
    mcp_server = build_mcp_server()
    https_app = build_https_mcp_app(mcp_server, token, mcp_path=mcp_path)
    http_app = build_plain_http_rejection_app(https_port=https_port, mcp_path=mcp_path)

    https_config = uvicorn.Config(
        https_app,
        host="127.0.0.1",
        port=https_port,
        ssl_certfile=str(cert_file),
        ssl_keyfile=str(key_file),
        log_level="warning",
    )
    http_config = uvicorn.Config(http_app, host="127.0.0.1", port=http_port, log_level="warning")

    https_server = uvicorn.Server(https_config)
    http_server = uvicorn.Server(http_config)

    https_task = asyncio.create_task(https_server.serve())
    http_task = asyncio.create_task(http_server.serve())

    for _ in range(200):
        if https_server.started and http_server.started:
            break
        await asyncio.sleep(0.02)
    else:
        raise RuntimeError("gateway servers did not start in time")

    try:
        yield RunningGateway(
            https_url=f"https://127.0.0.1:{https_port}",
            http_url=f"http://127.0.0.1:{http_port}",
            mcp_path=mcp_path,
            cert_file=cert_file,
            token_value=bearer_token_value,
        )
    finally:
        https_server.should_exit = True
        http_server.should_exit = True
        await asyncio.gather(https_task, http_task)


@dataclass(frozen=True)
class RunningBillingGateway:
    """Like ``RunningGateway``, plus direct handles to the billing wiring.

    The direct ``store``/``backend`` handles let a test assert on the
    synthetic backend's charge count and the durable idempotency store
    from outside the MCP protocol, while the actual tool calls below
    still go through the real MCP SDK transport end to end.
    """

    https_url: str
    mcp_path: str
    cert_file: Path
    token_value: str
    store: IdempotencyStore
    backend: SyntheticBillingBackend


@pytest_asyncio.fixture
async def running_billing_gateway(
    dev_tls_cert: tuple[Path, Path],
    bearer_token_file: Path,
    bearer_token_value: str,
    tmp_path: Path,
) -> AsyncIterator[RunningBillingGateway]:
    """Start the real HTTPS MCP app with the idempotency-gated billing tool wired in.

    The paid backend here is always ``SyntheticBillingBackend`` -- this
    never calls, and never pretends to call, a real paid upstream (Flow
    or otherwise).
    """
    cert_file, key_file = dev_tls_cert
    https_port = _free_tcp_port()
    mcp_path = "/mcp"

    token = load_bearer_token(bearer_token_file)
    store = IdempotencyStore(tmp_path / "idem.sqlite3")
    backend = SyntheticBillingBackend()
    gateway = BillingGateway(store, backend)
    mcp_server = build_mcp_server(billing_gateway=gateway)
    https_app = build_https_mcp_app(mcp_server, token, mcp_path=mcp_path)

    https_config = uvicorn.Config(
        https_app,
        host="127.0.0.1",
        port=https_port,
        ssl_certfile=str(cert_file),
        ssl_keyfile=str(key_file),
        log_level="warning",
    )
    https_server = uvicorn.Server(https_config)
    https_task = asyncio.create_task(https_server.serve())

    for _ in range(200):
        if https_server.started:
            break
        await asyncio.sleep(0.02)
    else:
        raise RuntimeError("billing gateway server did not start in time")

    try:
        yield RunningBillingGateway(
            https_url=f"https://127.0.0.1:{https_port}",
            mcp_path=mcp_path,
            cert_file=cert_file,
            token_value=bearer_token_value,
            store=store,
            backend=backend,
        )
    finally:
        https_server.should_exit = True
        await https_task
        store.close()
