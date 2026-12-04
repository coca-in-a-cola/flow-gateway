"""Real-browser reproduction of the 4th durable-UNKNOWN incident and proof
of its fix (task t_ca5fa629): the configured ``--flow-project-url`` can
redirect to a generic application root instead of the specific project.
Live, read-only CDP inspection on ``webdock-agy`` found every open page
target for the configured project URL reporting the generic root while
still exposing a matching composer/submit selector contract -- so a submit
got genuinely dispatched against the wrong page and then waited the full
240s for a result that could never appear there.

Like ``test_flow_driver_click_target_drift.py``, this is deliberately NOT a
``FakeCdpLink`` double: the defect is in what a REAL browser's real
``location``/navigation state looks like after a real redirect, which no
string-matching fake can reproduce. Spins up a real, local, headless
Chromium against two local ``file://`` fixtures (no network access needed
or used) -- never ``flow.google.com``.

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

from flow_gateway_independent.flow_driver import (
    FlowProjectUrlMismatch,
    WebSocketCdpLink,
)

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
        pytest.skip("no chromium/google-chrome binary on PATH -- skipping real-browser redirect test")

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
        except FlowProjectUrlMismatch:
            raise  # the one exception this helper must NOT swallow/retry
        except Exception as exc:  # noqa: BLE001 -- Chrome may not be listening yet
            last_exc = exc
            time.sleep(0.3)
    raise AssertionError(f"chromium never became reachable on 127.0.0.1:{port}: {last_exc}")


async def test_redirect_to_generic_root_raises_clean_mismatch(chrome_debug_port, tmp_path: Path) -> None:
    """The exact live incident shape: the configured project URL's own
    document immediately (client-side) navigates to a DIFFERENT local
    path standing in for Flow's generic application root. ``open_tab``
    must raise ``FlowProjectUrlMismatch`` -- never return a link, never
    raise the generic ``FlowAmbiguousResult`` -- and must leave no
    lingering CDP target behind.
    """
    root_fixture = tmp_path / "generic_root.html"
    root_fixture.write_text(
        "<!DOCTYPE html><html><body>generic application root, no project context</body></html>",
        encoding="utf-8",
    )
    project_fixture = tmp_path / "project_abc123.html"
    project_fixture.write_text(
        f'<!DOCTYPE html><html><body><script>location.replace({root_fixture.as_uri()!r});</script></body></html>',
        encoding="utf-8",
    )

    with pytest.raises(FlowProjectUrlMismatch):
        await _open_with_retry(chrome_debug_port, project_fixture.as_uri())

    # No target left open on this debug port after the clean mismatch.
    import json
    import urllib.request

    # /json/close acknowledges the request before Chromium removes the target.
    # Poll the actual target list rather than assuming removal is synchronous.
    deadline = time.monotonic() + 5.0
    while True:
        with urllib.request.urlopen(f"http://127.0.0.1:{chrome_debug_port}/json/list", timeout=5) as resp:
            targets = json.loads(resp.read())
        leftover_pages = [t for t in targets if t.get("type") == "page" and t.get("url", "").startswith(project_fixture.as_uri()[: project_fixture.as_uri().rfind("/")])]
        if not leftover_pages or time.monotonic() >= deadline:
            break
        await asyncio.sleep(0.05)
    assert leftover_pages == [], f"the mismatched tab must be closed, not left open: {leftover_pages}"


async def test_matching_path_does_not_raise(chrome_debug_port, tmp_path: Path) -> None:
    """Non-regression: a page that loads directly at the configured path
    (the common case, and every pre-existing click-target-drift/composer
    fixture using ``fixture_path.as_uri()`` with no redirect) must open
    cleanly, exactly as before this fix.
    """
    fixture = tmp_path / "project_abc123.html"
    fixture.write_text("<!DOCTYPE html><html><body>the real project page</body></html>", encoding="utf-8")

    link = await _open_with_retry(chrome_debug_port, fixture.as_uri())
    try:
        current_url = await link.evaluate("location.href")
        assert current_url == fixture.as_uri()
    finally:
        await link.close()


async def test_bare_root_configured_url_skips_the_check(chrome_debug_port, tmp_path: Path) -> None:
    """A configured URL with no meaningful path (e.g. a bare scheme+host)
    has nothing specific to drift away from -- the new check must not
    fire even if the loaded document's own path differs.
    """
    fixture = tmp_path / "anything.html"
    fixture.write_text("<!DOCTYPE html><html><body>anything</body></html>", encoding="utf-8")

    # A file:// URI always carries a path, so exercise the bare-root skip
    # directly against the helper instead of forging a path-less file URL.
    link = await _open_with_retry(chrome_debug_port, fixture.as_uri())
    try:
        await link._verify_landed_path("file://")  # bare scheme+host, no path
    finally:
        await link.close()
