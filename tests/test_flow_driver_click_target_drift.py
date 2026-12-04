"""Faithful, fully offline reproduction of the real production incident
(two real ``flow-gateway-python`` submits under systemd dispatched a click,
then waited the full 240s with zero new media tiles -- see
``docs/slice5_click_target_drift_fix.md``) and proof of its fix.

This file is the one test in the suite that is deliberately NOT a
``FakeCdpLink`` double: ``FakeCdpLink`` pattern-matches on the *text* of the
JS expression the driver sends and returns a canned Python value, so it can
prove the driver's control flow (contract -> insert -> click -> correlate)
but it can never prove that the *JS itself*, once actually executed by a
real browser's real hit-testing/CSS engine, resolves to the coordinates it
claims. The live incident was exactly a case where the JS's own claimed
coordinates (a `pointer-events: none` button's own rect) do not correspond
to where a real click is actually delivered -- a defect no string-matching
fake can ever catch.

So this spins up a real, local, headless Chromium (no network access
needed or used -- the test page is a `file://` fixture on disk, never
`flow.google.com`), loads a tiny synthetic HTML fixture that reproduces the
*exact* DOM shape confirmed live on `webdock-agy` (a `<button>` carrying the
`arrow_forward` `<mat-icon>`, CSS `pointer-events: none`, nested inside a
custom-element-shaped host that owns the real click handler and whose own
box does NOT fully overlap the button's box -- both facts confirmed live via
read-only CDP probes, see the task's incident report), and exercises the
REAL production code (`_icon_button_js` and `WebSocketCdpLink.click_at`)
against it -- zero mocks below the CDP transport layer.

Skips cleanly (not an error) when no `chromium`/`google-chrome` binary is
on PATH, so this stays a no-op on a CI image without a browser installed.
"""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from flow_gateway_independent.flow_driver import SUBMIT_ICON, WebSocketCdpLink, _icon_button_js

pytestmark = pytest.mark.asyncio

_CHROME_BINARY = shutil.which("google-chrome-stable") or shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")

# The exact DOM shape confirmed live (docs/slice5_click_target_drift_fix.md):
# a plain, generic tag name standing in for the real vendor custom element
# is enough -- this module's selectors only ever look for a <button> with a
# <mat-icon> child by *text content*, never by the host's own tag name, so
# a synthetic "fake-flow-generate-icon-button" is a faithful stand-in.
_FIXTURE_HTML = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>click-target-drift fixture</title></head>
<body style="margin:0;">
<flow-creative-agent-prompt-box id="scope">
  <div contenteditable="true" style="position:fixed; left:10px; top:10px; width:10px; height:10px;"></div>
  <fake-flow-generate-icon-button id="host"
      style="display:block; position:fixed; left:100px; top:100px; width:20px; height:20px;"
      onclick="window.__hostClicks = (window.__hostClicks || 0) + 1;">
    <button id="inner"
        style="position:fixed; left:130px; top:100px; width:20px; height:20px; pointer-events:none; margin:0; padding:0; border:0; background:transparent;"
        onclick="window.__innerButtonClicks = (window.__innerButtonClicks || 0) + 1;">
      <mat-icon>arrow_forward</mat-icon>
    </button>
  </fake-flow-generate-icon-button>
</flow-creative-agent-prompt-box>
</body></html>
"""


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
async def real_chromium_tab(tmp_path: Path):
    if _CHROME_BINARY is None:
        pytest.skip("no chromium/google-chrome binary on PATH -- skipping real-browser click-target test")

    fixture_path = tmp_path / "fixture.html"
    fixture_path.write_text(_FIXTURE_HTML, encoding="utf-8")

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
        deadline = time.time() + 15.0
        link = None
        last_exc: Exception | None = None
        while time.time() < deadline:
            try:
                link = await WebSocketCdpLink.open_tab(port, fixture_path.as_uri())
                break
            except Exception as exc:  # noqa: BLE001 -- Chrome may not be listening yet
                last_exc = exc
                time.sleep(0.3)
        if link is None:
            pytest.fail(f"chromium never became reachable on 127.0.0.1:{port}: {last_exc}")
        yield link
        await link.close()
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


async def test_click_resolution_skips_pointer_events_none_wrapper(real_chromium_tab) -> None:
    """The real production fix: ``_icon_button_js(mode="rect")`` must
    resolve to the HOST element's own coordinates (the real click
    receiver), not the inner ``pointer-events: none`` button's -- and a
    real dispatched click at that point must actually land on the host.
    """
    link = real_chromium_tab

    rect_json = await link.evaluate(_icon_button_js("#scope", SUBMIT_ICON, mode="rect"))
    assert rect_json is not None, "fix must resolve a clickable target, not give up"
    point = json.loads(rect_json)

    # The resolved point must fall inside the HOST's box (x: [100,120],
    # y: [100,120]) and clearly OUTSIDE the inner button's box
    # (x: [130,150]) -- proving this is the host's rect, not the button's.
    assert 100.0 <= point["x"] <= 120.0, f"expected host's own x range, got {point}"
    assert 100.0 <= point["y"] <= 120.0, f"expected host's own y range, got {point}"

    # Dispatch a REAL Input.dispatchMouseEvent press+release pair at that
    # point -- the exact same call _click_submit makes in production.
    await link.click_at(point["x"], point["y"])

    counters = await link.evaluate("JSON.stringify({host: window.__hostClicks || 0, inner: window.__innerButtonClicks || 0})")
    parsed = json.loads(counters)
    assert parsed["host"] == 1, f"expected exactly one real click delivered to the host, got {parsed}"
    assert parsed["inner"] == 0, f"the pointer-events:none inner button must never receive the click, got {parsed}"


async def test_naive_click_at_inner_button_rect_reproduces_the_live_incident(real_chromium_tab) -> None:
    """Negative control reproducing the PRE-FIX bug byte-for-byte: clicking
    the raw ``<button>``'s own ``getBoundingClientRect()`` center (what
    ``_icon_button_js`` computed before this fix) lands nowhere useful --
    this is the exact mechanism behind the two real ``prod-py-live*``
    submits that dispatched a click and then saw zero new media for the
    full 240s.
    """
    link = real_chromium_tab

    naive_point_json = await link.evaluate(
        "(() => {const scope = document.querySelector('#scope');"
        "const btn = [...scope.querySelectorAll('button')].find(b => {"
        "const icon = b.querySelector('mat-icon');"
        "return icon && icon.textContent.trim() === 'arrow_forward';"
        "});"
        "if (!btn) return null; const r = btn.getBoundingClientRect();"
        "return JSON.stringify({x: r.x + r.width / 2, y: r.y + r.height / 2});})()"
    )
    assert naive_point_json is not None
    naive_point = json.loads(naive_point_json)
    # Sanity: this really is the inner button's box (x: [130,150]), not the host's.
    assert 130.0 <= naive_point["x"] <= 150.0

    await link.click_at(naive_point["x"], naive_point["y"])

    counters = await link.evaluate("JSON.stringify({host: window.__hostClicks || 0, inner: window.__innerButtonClicks || 0})")
    parsed = json.loads(counters)
    assert parsed["host"] == 0, "the naive (pre-fix) click must NOT reach the real control -- that is the bug"
    assert parsed["inner"] == 0, "pointer-events:none means the inner button itself never receives it either"


async def test_unwrapped_button_still_resolves_to_itself(real_chromium_tab) -> None:
    """Non-regression: an ordinary button (no pointer-events:none wrapper,
    the common case and every pre-existing FakeCdpLink test's assumption)
    must still resolve to -- and click -- itself, unchanged.
    """
    link = real_chromium_tab

    # Make the inner button a normal, directly-clickable control for this
    # one check (read-only DOM mutation of our OWN disposable fixture page,
    # not flow.google.com) and point its own click handler at a counter.
    await link.evaluate(
        "(() => {const btn = document.querySelector('#inner');"
        "btn.style.pointerEvents = 'auto'; return true;})()"
    )

    rect_json = await link.evaluate(_icon_button_js("#scope", SUBMIT_ICON, mode="rect"))
    point = json.loads(rect_json)
    assert 130.0 <= point["x"] <= 150.0, f"expected the button's OWN rect now that it is clickable, got {point}"

    await link.click_at(point["x"], point["y"])
    counters = await link.evaluate("JSON.stringify({host: window.__hostClicks || 0, inner: window.__innerButtonClicks || 0})")
    parsed = json.loads(counters)
    assert parsed["inner"] == 1, f"a normal, unwrapped button must still receive its own click, got {parsed}"
