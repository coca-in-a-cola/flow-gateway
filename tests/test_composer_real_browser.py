"""Offline Chromium/CDP acceptance for the real composer probe and input."""
from pathlib import Path

import pytest

from flow_gateway_independent.flow_driver import FlowBrowserBackend, FlowComposerNotFocused, FlowPromptNotInserted
from tests.test_flow_driver_click_target_drift import real_chromium_tab

pytestmark = pytest.mark.asyncio


def backend(tmp_path: Path):
    return FlowBrowserBackend(cdp_link_factory=lambda: None, evidence_dir=tmp_path,
                              composer_focus_poll_timeout_s=0.1, composer_focus_poll_interval_s=0.02)


async def test_real_focus_event_and_exact_insertion(real_chromium_tab, tmp_path):
    link = real_chromium_tab
    attempt = {"focus_attempts": [], "insertion_confirmed": False}
    attempts = await backend(tmp_path)._insert_prompt(link, "synthetic prompt", attempt)
    assert attempts == len(attempt["focus_attempts"])
    assert any("focus" in record["events"] or record["already_focused"]
               for record in attempt["focus_attempts"])
    assert attempt["insertion_confirmed"]
    assert await link.evaluate("document.querySelector('[contenteditable]').innerText") == "synthetic prompt"


async def test_real_never_focusable_fails_before_insertion(real_chromium_tab, tmp_path):
    link = real_chromium_tab
    await link.evaluate("document.querySelector('[contenteditable]').setAttribute('inert','')")
    attempt = {"focus_attempts": [], "insertion_confirmed": False}
    with pytest.raises(FlowComposerNotFocused):
        await backend(tmp_path)._insert_prompt(link, "synthetic prompt", attempt)
    assert not attempt["insertion_confirmed"]
    assert await link.evaluate("document.querySelector('[contenteditable]').innerText") == ""


async def test_real_stale_content_refuses_before_insertion(real_chromium_tab, tmp_path):
    link = real_chromium_tab
    await link.evaluate("document.querySelector('[contenteditable]').innerText='stale'")
    attempt = {"focus_attempts": [], "insertion_confirmed": False}
    with pytest.raises(FlowPromptNotInserted):
        await backend(tmp_path)._insert_prompt(link, "synthetic prompt", attempt)
    assert not attempt["insertion_confirmed"]
    assert await link.evaluate("document.querySelector('[contenteditable]').innerText") == "stale"
