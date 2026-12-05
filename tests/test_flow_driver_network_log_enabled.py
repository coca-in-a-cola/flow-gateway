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

    This separately checks a request triggered after open_tab returns;
    the ordering regression below covers navigation-triggered requests.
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


async def test_navigation_subresource_requires_network_enabled_first(chrome_debug_port, tmp_path: Path) -> None:
    import urllib.parse
    import websockets
    from flow_gateway_independent.flow_driver import _http_json

    (tmp_path / "early.js").write_text("window.earlyResourceLoaded = true;", encoding="utf-8")
    page = tmp_path / "ordered.html"
    page.write_text('<script src="early.js"></script>', encoding="utf-8")
    url = page.as_uri()

    link = await _open_with_retry(chrome_debug_port, url)
    try:
        await link.evaluate("1")  # Drain events queued after Page.navigate.
        assert await link.evaluate("window.earlyResourceLoaded") is True
        assert link.create_capture_diagnostics()["network_enabled_before_navigation"] is True
        assert any(e["resourceType"] == "Script" and e["url"].endswith("/early.js")
                   for e in link.network_log_sample())
    finally:
        await link.close()

    # Reproduce the old ordering deterministically: navigation completes before
    # attaching and enabling Network, so CDP cannot replay its subresource.
    target = _http_json(f"http://127.0.0.1:{chrome_debug_port}/json/new?{urllib.parse.quote(url, safe='')}", method="PUT")
    ws = await websockets.connect(target["webSocketDebuggerUrl"])
    late = WebSocketCdpLink(ws, target_id=target["id"], debug_port=chrome_debug_port)
    try:
        await late._wait_for_load(timeout_s=20, expected_url=url)
        assert await late.evaluate("window.earlyResourceLoaded") is True
        await late._send("Network.enable")
        await late.evaluate("1")
        assert not any(e["resourceType"] == "Script" for e in late.network_log_sample())
        assert late.create_capture_diagnostics()["network_enabled_before_navigation"] is False
    finally:
        await late.close()
