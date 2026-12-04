"""Real-browser proof that re-enabling ``Network.enable`` (task t_ca5fa629
follow-up) actually makes ``network_log_sample()`` non-empty on a real
page load, and that every entry it returns is already sanitized.

Deliberately NOT a ``FakeCdpLink`` double (same reasoning as
``test_flow_driver_project_url_redirect.py``): whether Chrome's own CDP
``Network.requestWillBeSent`` events actually arrive, and in what shape,
is exactly the real-world behavior this follow-up depends on. Spins up a
real, local, headless Chromium against a local ``file://`` fixture (no
network access needed or used) -- never ``flow.google.com``.

Skips cleanly (not an error) when no chromium/google-chrome binary is on
PATH.
"""

from __future__ import annotations

import asyncio
import shutil
import socket
import subprocess
import time
from pathlib import Path

import pytest

from flow_gateway_independent.flow_driver import WebSocketCdpLink

pytestmark = pytest.mark.asyncio

_CHROME_BINARY = (
    shutil.which("google-chrome-stable")
    or shutil.which("google-chrome")
    or shutil.which("chromium")
    or shutil.which("chromium-browser")
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def chrome_debug_port(tmp_path: Path):
    if _CHROME_BINARY is None:
        pytest.skip("no chromium/google-chrome binary on PATH -- skipping real-browser network-log test")

    port = _free_port()
    user_data_dir = tmp_path / "chrome-profile"
    proc = subprocess.Popen(
        [
            _CHROME_BINARY,
            f"--remote-debugging-port={port}",
            f"--user-data-dir={user_data_dir}",
            "--headless=new",
            "--no-first-run",
            "--no-sandbox",  # disposable sandbox-dir profile in a test container; never used in production
            "--disable-gpu",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        yield port
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


async def _open_with_retry(port: int, url: str, *, timeout_s: float = 20.0) -> WebSocketCdpLink:
    deadline = time.time() + 15.0
    last_exc: Exception | None = None
    while time.time() < deadline:
        try:
            return await WebSocketCdpLink.open_tab(port, url, timeout_s=timeout_s)
        except Exception as exc:  # noqa: BLE001 -- Chrome may not be listening yet
            last_exc = exc
            time.sleep(0.3)
    raise AssertionError(f"chromium never became reachable on 127.0.0.1:{port}: {last_exc}")


async def test_network_enable_populates_sanitized_log(chrome_debug_port, tmp_path: Path) -> None:
    """A real network request, triggered well AFTER ``open_tab`` returns,
    must produce a ``network_log_sample()`` entry (non-regression proof
    that ``Network.enable`` is actually on, not just that the sanitizer
    unit tests pass in isolation), and that entry's url must already be
    query/fragment/opaque-path-segment-free.

    Deliberately does NOT rely on the fixture page's OWN initial
    navigation request: that request can start (via ``/json/new?url=``)
    before this driver's WebSocket has even connected, let alone sent
    ``Network.enable`` -- CDP only delivers events for requests that
    START after the domain is enabled, so a request from before
    ``open_tab`` returns is not guaranteed to be observed (confirmed by
    hand against this exact fixture shape; not reproduced flaky-by-luck
    here). The real production submit this follows up on is unaffected
    by that same-tab-creation race: the submit click happens many
    seconds after ``open_tab`` already returned, long after
    ``Network.enable`` took effect.
    """
    pixel_png = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS"
        b"\xde\x00\x00\x00\x0cIDAT\x08\xd7c\x60\x00\x00\x00\x02\x00\x01\xe2\x21\xbc\x33\x00\x00\x00\x00"
        b"IEND\xaeB`\x82"
    )
    (tmp_path / "pixel.png").write_bytes(pixel_png)
    fixture = tmp_path / "index.html"
    fixture.write_text("<!DOCTYPE html><html><body>network-log fixture page</body></html>", encoding="utf-8")

    link = await _open_with_retry(chrome_debug_port, fixture.as_uri())
    try:
        # A request dispatched well after open_tab returned -- Network.enable
        # has unambiguously already taken effect by this point.
        await link.evaluate(
            "(() => {const i = document.createElement('img'); "
            "i.src = 'pixel.png?should-be-stripped=1#frag'; "
            "document.body.appendChild(i); return true;})()"
        )
        sample: list[dict[str, str]] = []
        for _ in range(15):
            await asyncio.sleep(0.2)
            await link.evaluate("1")  # drains any buffered CDP events, see WebSocketCdpLink._send
            sample = link.network_log_sample()
            if sample:
                break
    finally:
        await link.close()

    assert sample, "Network.enable must be active: expected the triggered image request to be logged"
    assert any(entry["resourceType"] == "Image" for entry in sample)
    for entry in sample:
        assert "?" not in entry["url"]
        assert "#" not in entry["url"]
        assert "should-be-stripped" not in entry["url"]
        assert set(entry) == {"method", "url", "resourceType"}
