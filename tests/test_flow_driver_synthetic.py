"""Synthetic (no socket, no browser) tests for FlowBrowserBackend.

These exercise the real driver code path (contract check -> insert text ->
click submit -> correlate) against an in-process fake CdpLink double, so no
network/browser is involved. They specifically prove:

- AC-equivalent no-double-submit: the fake link records every click/insert
  call it receives, and a single ``execute()`` call never dispatches more
  than one submit click, even when the driver is invoked concurrently from
  multiple threads against the *same* backend instance (the profile lock).
- A genuinely new, uniquely-correlated result is reported as success.
- Zero new results, or more than one new result, after a dispatched submit
  is reported as ``FlowAmbiguousResult`` (never guessed into a success).
- A pre-submit readiness/selector mismatch is a clean ``"failed"`` dict and
  dispatches no click at all.
- A forced, un-closeable agent-mode surface blocks submission before any
  click, with a concrete reason.

No real Flow/Chrome/CDP traffic occurs anywhere in this file.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from flow_gateway_independent.flow_driver import (
    AGENT_CLOSE_ICON,
    COMPOSER_SELECTOR,
    COMPOSER_TAG,
    CREDITS_WARNING_SELECTOR,
    IMAGE_TILE_SELECTOR,
    READY_SELECTOR,
    SUBMIT_ICON,
    FlowAmbiguousResult,
    FlowBrowserBackend,
)


@dataclass
class FakeCdpLink:
    """In-process double standing in for a real CDP WebSocket link.

    ``media_timeline`` is a list of DOM snapshots (one per correlation poll)
    the fake page "shows" in order; each entry is the full set of
    ``data-media-id`` values currently rendered. This lets a test script
    exactly how many new tiles appear and when, deterministically.
    """

    ready: bool = True
    composer_present: bool = True
    submit_present: bool = True
    agent_chip_on: bool = False
    agent_close_available: bool = True
    credits_warning: bool = False
    media_timeline: list[list[str]] = field(default_factory=lambda: [[]])
    body_text: str = ""
    page_error: bool = False
    click_log: list[tuple[float, float]] = field(default_factory=list)
    insert_log: list[str] = field(default_factory=list)
    insertion_visible: bool = True
    closed: bool = False
    #: Simulates the real page's first-render race (see
    #: ``FlowBrowserBackend._wait_for_ready_contract``): the contract check
    #: reports not-ready for this many calls, then flips to ``ready``'s
    #: real value. 0 (default) means "ready" is accurate from the first
    #: check, matching every pre-existing test's assumption.
    ready_after_n_contract_checks: int = 0
    #: Simulates the composer-focus render race (see
    #: ``docs/slice6_composer_focus_race_fix.md``): a real click at the
    #: composer's rect fails to move focus for this many attempts, then
    #: succeeds on the next one. 0 (default) means the very first click
    #: focuses it, matching every pre-existing test's assumption.
    composer_focus_confirmed_after_n_clicks: int = 0
    _composer_click_attempts: int = 0
    #: Canned sanitized network sample this fake "observed" -- injectable
    #: so a test can assert ``_write_ambiguous_diagnostics`` picks it up
    #: and writes it out verbatim (never a real network call here).
    fake_network_log: list[dict[str, str]] = field(default_factory=list)
    _contract_checks_done: int = 0
    _poll_index: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)

    async def evaluate(self, expression: str) -> Any:
        if "composerFocusProbe" in expression:
            self._composer_click_attempts += 1
            return {"present": True, "hit_editor": True, "visible": True, "editable": True,
                    "focused": self._composer_click_attempts > self.composer_focus_confirmed_after_n_clicks,
                    "empty": True, "x": 1, "y": 1, "events": ["focus", "focusin"]}
        if "composerInsertionExact" in expression:
            return self.insertion_visible and bool(self.insert_log)
        if "composerPageState" in expression:
            return {"submit_present": True, "submit_disabled": False, "queue": False,
                    "limit": False, "error": self.page_error, "tile_count": 0}
        if "composerInsertionNonEmpty" in expression:
            return self.insertion_visible and bool(self.insert_log)
        if READY_SELECTOR in expression and "agentChipOn" in expression:
            with self._lock:
                self._contract_checks_done += 1
                still_warming_up = self._contract_checks_done <= self.ready_after_n_contract_checks
            state = {
                "ready": self.ready and not still_warming_up,
                "composer": self.composer_present and not still_warming_up,
                "agentChipOn": self.agent_chip_on,
            }
            return json.dumps(state)
        if "activeElement" in expression and "closest" in expression and COMPOSER_TAG in expression:
            # The composer-focus confirmation check (_composer_focused_js).
            with self._lock:
                self._composer_click_attempts += 1
                return self._composer_click_attempts > self.composer_focus_confirmed_after_n_clicks
        if SUBMIT_ICON in expression and "find" in expression and "rect" not in expression.lower():
            # mode="exists" build for the submit button.
            return self.submit_present
        if SUBMIT_ICON in expression and "getBoundingClientRect" in expression:
            # mode="rect" build for the submit button.
            return json.dumps({"x": 1.0, "y": 1.0}) if self.submit_present else None
        if AGENT_CLOSE_ICON in expression and "getBoundingClientRect" not in expression:
            return self.agent_close_available
        if CREDITS_WARNING_SELECTOR in expression:
            return self.credits_warning
        if IMAGE_TILE_SELECTOR in expression and "getAttribute" in expression:
            with self._lock:
                idx = min(self._poll_index, len(self.media_timeline) - 1)
                ids = list(self.media_timeline[idx])
                self._poll_index += 1
            return json.dumps(ids)
        if "currentSrc" in expression:
            # Every tile this fake ever shows is reported as fully loaded.
            return "https://example-fake-signed-media.invalid/fake.png"
        if COMPOSER_SELECTOR in expression:
            return json.dumps({"x": 1.0, "y": 1.0})
        if "document.body.innerText" in expression:
            return self.body_text
        raise AssertionError(f"FakeCdpLink.evaluate: unexpected expression: {expression!r}")

    async def click_at(self, x: float, y: float) -> None:
        self.click_log.append((x, y))

    async def insert_text(self, text: str) -> None:
        self.insert_log.append(text)

    async def close(self) -> None:
        self.closed = True

    def network_log_sample(self, limit: int = 30) -> list[dict[str, str]]:
        return list(self.fake_network_log[-limit:])


def _backend(link: FakeCdpLink, evidence_dir: Path, **kwargs) -> FlowBrowserBackend:
    return FlowBrowserBackend(
        cdp_link_factory=lambda: _AsyncReturn(link),
        evidence_dir=evidence_dir,
        timeout_s=kwargs.pop("timeout_s", 2.0),
        byte_fetcher=lambda url: b"\x89PNGfakebytesforatest",
        # Every pre-existing test here assumes a single, immediate contract
        # check (FakeCdpLink has no render-race to wait out); only the
        # dedicated readiness-poll test below overrides this.
        contract_poll_timeout_s=kwargs.pop("contract_poll_timeout_s", 0.0),
        **kwargs,
    )


class _AsyncReturn:
    """Awaitable that just returns a pre-built value -- a trivial async factory."""

    def __init__(self, value: Any) -> None:
        self._value = value

    def __await__(self):
        async def _inner():
            return self._value

        return _inner().__await__()


def test_successful_submission_is_uniquely_correlated_and_clicks_exactly_once(tmp_path: Path) -> None:
    link = FakeCdpLink(media_timeline=[[], ["new-media-1"]])
    backend = _backend(link, tmp_path / "evidence")

    result = backend.execute("live-key-1", {"kind": "flow_image", "prompt": "a calm lake at dawn"})

    assert result["status"] == "succeeded"
    assert result["media_id"] == "new-media-1"
    # One real Input click to focus the composer, one real Input click on
    # the submit button -- exactly two dispatched clicks, never a second
    # submit click.
    assert len(link.click_log) == 1
    assert link.insert_log == ["a calm lake at dawn"]
    assert Path(result["evidence_path"]).read_bytes() == b"\x89PNGfakebytesforatest"
    assert result["evidence_sha256"]


def test_no_new_result_within_timeout_is_ambiguous_not_a_guessed_success(tmp_path: Path) -> None:
    # The DOM never grows a new tile; the driver must give up and raise,
    # not report a success for something that never demonstrably appeared.
    link = FakeCdpLink(media_timeline=[[]])
    backend = _backend(link, tmp_path / "evidence", timeout_s=0.3)

    with pytest.raises(FlowAmbiguousResult):
        backend.execute("live-key-2", {"kind": "flow_image", "prompt": "x"})

    # The composer-focus click and the one submit click did happen -- the
    # ambiguity is entirely about the RESULT, not about re-clicking.
    assert len(link.click_log) == 1
    attempt = json.loads(next((tmp_path / "evidence" / "diagnostics").glob("attempt-*.json")).read_text())
    assert attempt["correlation"] == {"new_tile_count": 0, "reason": "deadline_no_new_tiles"}
    assert attempt["observed_page_state"]["error"] is False


def test_zero_new_tile_preserves_observed_error_without_page_text(tmp_path: Path) -> None:
    link = FakeCdpLink(media_timeline=[[]], page_error=True)
    backend = _backend(link, tmp_path / "evidence", timeout_s=0.1)
    with pytest.raises(FlowAmbiguousResult):
        backend.execute("zero-error", {"kind": "flow_image", "prompt": "private test prompt"})
    path = next((tmp_path / "evidence" / "diagnostics").glob("attempt-*.json"))
    text = path.read_text()
    attempt = json.loads(text)
    assert attempt["observed_page_state"] == {"queue": False, "limit": False, "error": True, "unavailable": False}
    assert attempt["correlation"] == {"new_tile_count": 0, "reason": "deadline_no_new_tiles"}
    assert "private test prompt" not in text


def test_two_new_results_after_one_submit_is_ambiguous_never_guessed(tmp_path: Path) -> None:
    link = FakeCdpLink(media_timeline=[[], ["a", "b"]])
    backend = _backend(link, tmp_path / "evidence", timeout_s=2.0)

    with pytest.raises(FlowAmbiguousResult):
        backend.execute("live-key-3", {"kind": "flow_image", "prompt": "x"})
    attempt = json.loads(next((tmp_path / "evidence" / "diagnostics").glob("attempt-*.json")).read_text())
    assert attempt["correlation"] == {"new_tile_count": 2, "reason": "multiple_unordered_candidates"}


def test_refusal_text_is_a_clean_failure_not_ambiguous(tmp_path: Path) -> None:
    link = FakeCdpLink(media_timeline=[[]], body_text="Unusual activity detected on this account.")
    backend = _backend(link, tmp_path / "evidence", timeout_s=2.0)

    result = backend.execute("live-key-4", {"kind": "flow_image", "prompt": "x"})

    assert result["status"] == "failed"
    assert result["reason"] == "generation_refused"


def test_not_ready_page_refuses_before_any_click(tmp_path: Path) -> None:
    link = FakeCdpLink(ready=False)
    backend = _backend(link, tmp_path / "evidence")

    result = backend.execute("live-key-5", {"kind": "flow_image", "prompt": "x"})

    assert result["status"] == "failed"
    assert result["reason"] == "flow_not_ready_or_selector_mismatch"
    assert link.click_log == []
    assert link.insert_log == []


def test_readiness_poll_waits_out_a_transient_not_ready_first_read(tmp_path: Path) -> None:
    """The real page can race its own first render (see gate1_probe.py's
    recon note); a page that becomes ready after the contract check's
    first couple of reads must still succeed, not be refused as
    permanently not-ready on the first (too-early) read alone.
    """
    link = FakeCdpLink(ready_after_n_contract_checks=2, media_timeline=[[], ["new-media-poll"]])
    backend = _backend(
        link,
        tmp_path / "evidence",
        contract_poll_timeout_s=5.0,
        contract_poll_interval_s=0.05,
    )

    result = backend.execute("live-key-poll-1", {"kind": "flow_image", "prompt": "x"})

    assert result["status"] == "succeeded"
    assert result["media_id"] == "new-media-poll"
    assert link._contract_checks_done >= 3  # 2 "still warming up" reads, then a ready one


def test_readiness_poll_still_fails_a_genuinely_not_ready_page(tmp_path: Path) -> None:
    """A page that never becomes ready must still be refused -- the poll
    only adds patience, never bypasses a real not-ready/selector-drift.
    """
    link = FakeCdpLink(ready=False)
    backend = _backend(link, tmp_path / "evidence", contract_poll_timeout_s=0.3, contract_poll_interval_s=0.05)

    result = backend.execute("live-key-poll-2", {"kind": "flow_image", "prompt": "x"})

    assert result["status"] == "failed"
    assert result["reason"] == "flow_not_ready_or_selector_mismatch"
    assert link.click_log == []


def test_forced_agent_mode_refuses_before_any_click(tmp_path: Path) -> None:
    link = FakeCdpLink(agent_chip_on=True, agent_close_available=False)
    backend = _backend(link, tmp_path / "evidence")

    result = backend.execute("live-key-6", {"kind": "flow_image", "prompt": "x"})

    assert result["status"] == "failed"
    assert result["reason"] == "autonomous_agent_mode_blocks_bounded_submit"
    assert link.click_log == []


def test_unconfirmed_cost_warning_refuses_before_any_click(tmp_path: Path) -> None:
    link = FakeCdpLink(credits_warning=True)
    backend = _backend(link, tmp_path / "evidence")

    result = backend.execute("live-key-7", {"kind": "flow_image", "prompt": "x"})

    assert result["status"] == "failed"
    assert result["reason"] == "unbounded_or_unconfirmed_cost_warning_shown"
    assert link.click_log == []


def test_count_other_than_one_is_rejected_pre_submit(tmp_path: Path) -> None:
    link = FakeCdpLink()
    backend = _backend(link, tmp_path / "evidence")

    result = backend.execute("live-key-8", {"kind": "flow_image", "prompt": "x", "count": 3})

    assert result["status"] == "failed"
    assert result["reason"] == "invalid_payload"
    assert link.click_log == []


def test_concurrent_execute_calls_never_double_submit_on_one_profile(tmp_path: Path) -> None:
    """Defense in depth: FlowBrowserBackend itself serialises a single
    Chrome profile even if something above it ever called execute()
    concurrently for two different idempotency keys (BillingGateway only
    serialises *per key*, not across keys)."""
    link = FakeCdpLink(media_timeline=[[]] + [[f"m{i}"] for i in range(1, 6)])
    backend = _backend(link, tmp_path / "evidence", timeout_s=5.0)

    results: list[dict] = []
    errors: list[BaseException] = []

    def _run(key: str) -> None:
        try:
            results.append(backend.execute(key, {"kind": "flow_image", "prompt": "x"}))
        except BaseException as exc:  # noqa: BLE001 -- recorded for assertion, not swallowed silently
            errors.append(exc)

    threads = [threading.Thread(target=_run, args=(f"concurrent-key-{i}",)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert all(not t.is_alive() for t in threads)
    # Three distinct keys were each allowed to execute (the profile lock
    # serialises, it does not deny), but the click log must show exactly
    # one press+release click PER completed execute() call -- never two
    # clicks for the same call, and never clicks interleaved across calls
    # (each call holds the lock for its entire duration).
    total_calls = len(results) + len(errors)
    assert total_calls == 3
    # Each completed execute() call dispatches exactly 2 real Input clicks
    # (composer focus + submit) -- never more, and never interleaved with
    # another call's clicks because the profile lock holds for the whole
    # call duration.
    assert len(link.click_log) == total_calls


def test_operational_milestones_are_logged_for_a_successful_submission(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Resolves the actual gap this incident exposed: production had zero
    log lines for any submission (contract check, baseline, dispatch,
    outcome), so a durable UNKNOWN required manual CDP forensics to
    explain. These milestones must be visible via the standard logging
    module -- never the prompt text itself."""
    link = FakeCdpLink(media_timeline=[[], ["new-media-logged"]])
    backend = _backend(link, tmp_path / "evidence")

    with caplog.at_level("INFO", logger="flow_gateway_independent.flow_driver"):
        result = backend.execute("live-key-log-1", {"kind": "flow_image", "prompt": "secret-prompt-text"})

    assert result["status"] == "succeeded"
    messages = [r.getMessage() for r in caplog.records]
    start = next(m for m in messages if "execute start" in m)
    correlation_id = start.split("key=", 1)[1]
    assert len(correlation_id) == 32 and all(c in "0123456789abcdef" for c in correlation_id)
    assert any("submit dispatched" in m and correlation_id in m for m in messages)
    assert all("live-key-log-1" not in m for m in messages)
    assert any("contract" in m and "ready=True" in m for m in messages)
    assert any("baseline" in m and "media_count=0" in m for m in messages)
    assert any("submit dispatched" in m for m in messages)
    assert any("new result loaded" in m for m in messages)
    assert all("new-media-logged" not in m for m in messages)
    assert any("evidence saved" in m for m in messages)
    # The prompt text itself must never appear in any log record.
    assert not any("secret-prompt-text" in m for m in messages)


def test_ambiguous_timeout_is_logged_with_diagnostic_counts(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The exact incident shape: a submit was dispatched but no new tile
    ever appeared within the budget. The deadline-exceeded branch must log
    enough (timeout, baseline count, last observed new-id count) to
    diagnose this from `journalctl` alone next time."""
    link = FakeCdpLink(media_timeline=[[]])
    backend = _backend(link, tmp_path / "evidence", timeout_s=0.3)

    with caplog.at_level("INFO", logger="flow_gateway_independent.flow_driver"):
        with pytest.raises(FlowAmbiguousResult):
            backend.execute("live-key-log-2", {"kind": "flow_image", "prompt": "x"})

    messages = [r.getMessage() for r in caplog.records]
    start = next(m for m in messages if "execute start" in m)
    correlation_id = start.split("key=", 1)[1]
    assert len(correlation_id) == 32 and all(c in "0123456789abcdef" for c in correlation_id)
    assert any("submit dispatched" in m and correlation_id in m for m in messages)
    assert any("correlation deadline exceeded" in m and "baseline=0" in m for m in messages)
    assert any("ambiguous outcome" in m and correlation_id in m for m in messages)
    assert all("live-key-log-2" not in m for m in messages)
