"""Tests for the composer-focus render race (the actual root cause of the
THIRD live UNKNOWN, after the slice5 click-target-drift fix was already
deployed) -- see ``docs/slice6_composer_focus_race_fix.md``.

Live, read-only CDP evidence (reproduced against the real production page,
zero Input.insertText/submit dispatched, nothing billed) measured that a
real click at the composer's own rect, dispatched the instant the
composer's PRESENCE selector starts matching, moved real browser focus
into it in 0/6 trials with no settle time and 12/12 trials with >=0.5s of
settle time. That means ``_insert_prompt`` was clicking, then calling
``Input.insertText`` into an unfocused page -- the text went nowhere, the
submit button therefore stayed disabled (empty prompt), and the dispatched
click on it produced exactly the observed symptom: contract ready, submit
"dispatched", zero new media for the full configured timeout, durable
UNKNOWN.

These tests exercise the FIX's control flow (retry the same real click
until focus is confirmed; a still-unconfirmed focus is a clean pre-submit
failure, never UNKNOWN) against an in-process ``FakeCdpLink`` double --
the same established pattern this suite already uses for the analogous
contract-readiness race (see
``test_readiness_poll_waits_out_a_transient_not_ready_first_read`` in
``test_flow_driver_synthetic.py``). No real network/browser is involved.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from flow_gateway_independent.flow_driver import FlowBrowserBackend, FlowComposerNotFocused
from tests.test_flow_driver_synthetic import FakeCdpLink, _backend


def test_composer_focus_race_is_resolved_by_retrying_the_same_click(tmp_path: Path) -> None:
    """The exact live mechanism: the first click(s) land before focus
    actually moves; a later retry (same click, same point) succeeds, and
    the submission proceeds normally -- never a second DISTINCT action,
    never a guess at a different element.
    """
    link = FakeCdpLink(
        composer_focus_confirmed_after_n_clicks=2,  # 1st, 2nd click: not yet focused; 3rd: focused
        media_timeline=[[], ["new-media-focus-retry"]],
    )
    backend = _backend(
        link,
        tmp_path / "evidence",
        composer_focus_poll_timeout_s=2.0,
        composer_focus_poll_interval_s=0.01,
    )

    result = backend.execute("live-key-focus-1", {"kind": "flow_image", "prompt": "a calm lake at dawn"})

    assert result["status"] == "succeeded"
    assert result["media_id"] == "new-media-focus-retry"
    assert len(link.click_log) == 1
    assert link.insert_log == ["a calm lake at dawn"]


def test_composer_focus_never_confirmed_is_a_clean_failure_not_unknown(tmp_path: Path) -> None:
    """When focus genuinely never lands (bounded retry budget exhausted),
    nothing was submitted -- this must be a clean, replayable ``"failed"``
    result, never a ``FlowAmbiguousResult``/durable UNKNOWN. No
    Input.insertText, no submit click.
    """
    link = FakeCdpLink(composer_focus_confirmed_after_n_clicks=10_000)  # never within budget
    backend = _backend(
        link,
        tmp_path / "evidence",
        composer_focus_poll_timeout_s=0.1,
        composer_focus_poll_interval_s=0.02,
    )

    result = backend.execute("live-key-focus-2", {"kind": "flow_image", "prompt": "x"})

    assert result["status"] == "failed"
    assert result["reason"] == "composer_focus_not_confirmed"
    assert link.insert_log == []
    assert link.click_log == []


def test_composer_focus_retry_does_not_touch_billing_or_idempotency(tmp_path: Path) -> None:
    """A composer-focus failure is caught and returned as a dict BEFORE it
    can ever reach ``BillingGateway.submit``'s generic ``except
    BaseException`` -> durable-UNKNOWN path; this asserts the backend
    itself never raises for this condition (the thing that previously
    would have turned into UNKNOWN had this been a bare exception).
    """
    link = FakeCdpLink(composer_focus_confirmed_after_n_clicks=10_000)
    backend = _backend(
        link,
        tmp_path / "evidence",
        composer_focus_poll_timeout_s=0.05,
        composer_focus_poll_interval_s=0.01,
    )

    # Must return normally (a dict), never raise FlowComposerNotFocused
    # (or anything else) out of execute() -- that is what BillingGateway
    # relies on to distinguish a clean failure from a real ambiguity.
    result = backend.execute("live-key-focus-3", {"kind": "flow_image", "prompt": "x"})
    assert isinstance(result, dict)
    assert result["status"] == "failed"


def test_insert_prompt_raises_flow_composer_not_focused_directly() -> None:
    """Unit-level check of the raised exception's own type, independent of
    how ``_execute_locked`` happens to catch it.
    """
    import asyncio

    link = FakeCdpLink(composer_focus_confirmed_after_n_clicks=10_000)
    backend = FlowBrowserBackend(
        cdp_link_factory=lambda: None,  # unused directly by _insert_prompt
        evidence_dir=Path("/tmp/unused-flow-gateway-test-evidence"),
        composer_focus_poll_timeout_s=0.05,
        composer_focus_poll_interval_s=0.01,
    )

    with pytest.raises(FlowComposerNotFocused):
        asyncio.run(backend._insert_prompt(link, "x"))
    assert link.insert_log == []


def test_empty_editor_after_insert_never_dispatches(tmp_path: Path) -> None:
    link = FakeCdpLink(insertion_visible=False)
    result = _backend(link, tmp_path / "evidence").execute(
        "fresh-insertion-test", {"kind": "flow_image", "prompt": "not recorded"}
    )
    assert result["status"] == "failed"
    assert result["reason"] == "composer_insertion_not_confirmed"
    assert len(link.click_log) == 0
    assert link.closed


def test_ambiguous_outcome_writes_sanitized_private_diagnostics(tmp_path: Path) -> None:
    """The exact diagnostic capture the owner asked for: on an ambiguous
    (durable-UNKNOWN-bound) outcome, a private, local, sanitized file is
    written with booleans/counts/host+path network entries -- never the
    prompt, never a media id, never a query string/signed URL/cookie.
    """
    link = FakeCdpLink(
        media_timeline=[[]],
        fake_network_log=[
            {"method": "POST", "url": "https://flow.google.com/_/AiSandboxAngularFrontend/data/batchexecute", "resourceType": "Fetch"},
        ],
    )
    evidence_dir = tmp_path / "evidence"
    backend = _backend(link, evidence_dir, timeout_s=0.1)

    with pytest.raises(Exception):  # FlowAmbiguousResult
        backend.execute("live-key-diag-1", {"kind": "flow_image", "prompt": "the secret prompt text"})

    diag_path = next((evidence_dir / "diagnostics").glob("ambiguous-*.json"))
    assert "live-key-diag-1" not in diag_path.name
    assert diag_path.exists()
    assert oct(diag_path.stat().st_mode)[-3:] == "600"
    payload = json.loads(diag_path.read_text(encoding="utf-8"))
    assert payload["baseline_media_count"] == 0
    assert payload["composer_focus_attempts"] == 1
    raw = diag_path.read_text(encoding="utf-8")
    assert "the secret prompt text" not in raw
    assert "https://" not in raw
    attempt_path = next((evidence_dir / "diagnostics").glob("attempt-*.json"))
    attempt = json.loads(attempt_path.read_text())
    assert attempt["submit_dispatched"] is True
    assert attempt["insertion_confirmed"] is True
    assert len(attempt["focus_attempts"]) == 1
    assert attempt["focus_attempts"][0]["events"] == ["focus", "focusin"]
    assert len(attempt["page_states"]) == 3
    assert all(state["tile_count"] == 0 for state in attempt["page_states"])
    assert "the secret prompt text" not in attempt_path.read_text()
    assert "https://" not in attempt_path.read_text()
    assert "new-media" not in attempt_path.read_text()
    assert attempt_path.stat().st_mode & 0o777 == 0o600
