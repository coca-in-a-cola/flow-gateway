"""Targeted tests for evidence-bytes verification in flow_driver.py.

Covers the exact incident this module's fix addresses: a cookie-less fetch
of a real Flow signed media URL silently returns a Google sign-in HTML page
instead of the image. These tests prove:

- The byte-level magic-number sniff and the Content-Type check each catch
  HTML on their own, and together catch a header that lies about the body.
- A genuinely image-shaped body (real magic bytes, consistent Content-Type)
  is accepted for every format Flow is known to return.
- ``_fetch_bytes_via_browser`` correctly threads the page's own
  Content-Type header back out alongside the decoded bytes.
- ``FlowBrowserBackend.execute`` -- exercised through the *default*
  byte-fetcher path (not the test-only override other synthetic tests use)
  -- raises ``FlowAmbiguousResult`` instead of reporting "succeeded" when
  the fetched evidence is HTML, even though the submit was dispatched and
  uniquely correlated. No HTML is ever written to the evidence directory.

No real Flow/Chrome/CDP/network traffic occurs anywhere in this file.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from flow_gateway_independent.flow_driver import (
    AGENT_CLOSE_ICON,
    COMPOSER_SELECTOR,
    CREDITS_WARNING_SELECTOR,
    IMAGE_TILE_SELECTOR,
    READY_SELECTOR,
    SUBMIT_ICON,
    FlowAmbiguousResult,
    FlowBrowserBackend,
    _fetch_bytes_via_browser,
    _looks_like_html,
    _sniff_image_type,
    _verify_image_evidence,
)

_PNG = b"\x89PNG\r\n\x1a\n" + b"fake-png-payload"
_JPEG = b"\xff\xd8\xff" + b"fake-jpeg-payload"
_GIF87 = b"GIF87a" + b"fake-gif-payload"
_GIF89 = b"GIF89a" + b"fake-gif-payload"
_WEBP = b"RIFF" + b"\x00\x00\x00\x00" + b"WEBP" + b"fake-webp-payload"
_HTML_SIGNIN_PAGE = b"<!doctype html><html><head><title>Sign in - Google Accounts</title></head></html>"


# ---------------------------------------------------------------------------
# _sniff_image_type / _looks_like_html -- pure byte-level checks.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "data,expected",
    [
        (_PNG, "png"),
        (_JPEG, "jpeg"),
        (_GIF87, "gif"),
        (_GIF89, "gif"),
        (_WEBP, "webp"),
    ],
)
def test_sniff_image_type_identifies_every_known_format(data: bytes, expected: str) -> None:
    assert _sniff_image_type(data) == expected


def test_sniff_image_type_returns_none_for_html_and_empty() -> None:
    assert _sniff_image_type(_HTML_SIGNIN_PAGE) is None
    assert _sniff_image_type(b"") is None
    assert _sniff_image_type(b"not an image at all") is None


def test_looks_like_html_detects_the_real_incident_shape() -> None:
    assert _looks_like_html(_HTML_SIGNIN_PAGE) is True
    assert _looks_like_html(b"  \n<!DOCTYPE html><html>") is True  # leading whitespace, mixed case


def test_looks_like_html_is_false_for_real_image_bytes() -> None:
    assert _looks_like_html(_PNG) is False
    assert _looks_like_html(_JPEG) is False
    assert _looks_like_html(_WEBP) is False


# ---------------------------------------------------------------------------
# _verify_image_evidence -- the combined gate FlowBrowserBackend.execute calls.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "content_type,data",
    [
        ("image/png", _PNG),
        ("image/png; charset=binary", _PNG),
        ("image/jpeg", _JPEG),
        ("image/gif", _GIF87),
        ("image/webp", _WEBP),
        ("", _PNG),  # unknown Content-Type (e.g. a test double) -- bytes alone must carry it
    ],
)
def test_verify_image_evidence_accepts_real_images(content_type: str, data: bytes) -> None:
    assert _verify_image_evidence(content_type, data) in ("png", "jpeg", "gif", "webp")


def test_verify_image_evidence_rejects_html_content_type() -> None:
    with pytest.raises(FlowAmbiguousResult, match="non-image Content-Type"):
        _verify_image_evidence("text/html; charset=utf-8", _HTML_SIGNIN_PAGE)


def test_verify_image_evidence_rejects_html_sniffed_bytes_even_with_no_content_type() -> None:
    # The exact real-world shape: whatever Content-Type (or lack of one)
    # came back, the body itself is unmistakably an HTML document.
    with pytest.raises(FlowAmbiguousResult, match="sniff as HTML"):
        _verify_image_evidence("", _HTML_SIGNIN_PAGE)


def test_verify_image_evidence_rejects_a_lying_image_content_type_over_html_bytes() -> None:
    # A mislabelled header must not short-circuit the byte-level sniff.
    with pytest.raises(FlowAmbiguousResult, match="sniff as HTML"):
        _verify_image_evidence("image/png", _HTML_SIGNIN_PAGE)


def test_verify_image_evidence_rejects_unrecognized_bytes() -> None:
    with pytest.raises(FlowAmbiguousResult, match="no known image magic-byte"):
        _verify_image_evidence("application/octet-stream", b"\x00\x01\x02\x03not-an-image")


def test_verify_image_evidence_rejects_content_type_magic_byte_mismatch() -> None:
    # Real PNG bytes, but a Content-Type claiming something non-image --
    # the mismatch itself must be treated as untrustworthy, not "close enough".
    with pytest.raises(FlowAmbiguousResult, match="mismatch"):
        _verify_image_evidence("application/pdf", _PNG)


# ---------------------------------------------------------------------------
# _fetch_bytes_via_browser -- threading Content-Type back out of the page.
# ---------------------------------------------------------------------------


@dataclass
class _FetchOnlyLink:
    """Minimal CdpLink double exercising only the in-page fetch expression."""

    content_type: str
    payload: bytes
    seen_expression: str = ""

    async def evaluate(self, expression: str) -> Any:
        self.seen_expression = expression
        assert "credentials: 'include'" in expression  # must reuse the page's own session
        b64 = base64.b64encode(self.payload).decode("ascii")
        return json.dumps({"contentType": self.content_type, "data": b64})

    async def click_at(self, x: float, y: float) -> None:  # pragma: no cover - unused here
        raise AssertionError("not used by this test")

    async def insert_text(self, text: str) -> None:  # pragma: no cover - unused here
        raise AssertionError("not used by this test")

    async def close(self) -> None:  # pragma: no cover - unused here
        raise AssertionError("not used by this test")


@pytest.mark.asyncio
async def test_fetch_bytes_via_browser_returns_content_type_and_decoded_bytes() -> None:
    link = _FetchOnlyLink(content_type="image/png", payload=_PNG)

    content_type, data = await _fetch_bytes_via_browser(link, "https://example-flow-media.invalid/signed")

    assert content_type == "image/png"
    assert data == _PNG


@pytest.mark.asyncio
async def test_fetch_bytes_via_browser_surfaces_the_html_incident_shape() -> None:
    """The literal bug this module fixes: a cookie-less/expired-session
    fetch of a signed Flow media URL comes back as an HTML sign-in page.
    The fetch itself must still succeed (HTTP 200) and hand the HTML back
    verbatim -- rejecting it is ``_verify_image_evidence``'s job, not the
    fetcher's."""
    link = _FetchOnlyLink(content_type="text/html; charset=utf-8", payload=_HTML_SIGNIN_PAGE)

    content_type, data = await _fetch_bytes_via_browser(link, "https://example-flow-media.invalid/signed")

    assert content_type == "text/html; charset=utf-8"
    assert data == _HTML_SIGNIN_PAGE
    with pytest.raises(FlowAmbiguousResult):
        _verify_image_evidence(content_type, data)


# ---------------------------------------------------------------------------
# End-to-end through FlowBrowserBackend.execute -- default byte-fetcher path
# (i.e. NOT the test-only override other synthetic tests use), proving the
# real incident is now caught instead of reported "succeeded".
# ---------------------------------------------------------------------------


@dataclass
class _FullFakeCdpLink:
    """A FakeCdpLink that also answers the in-page authenticated-fetch
    expression used by the *default* byte-fetcher path -- the exact path
    production uses and the one the original bug lived in (pre-existing
    synthetic tests all override ``byte_fetcher`` and never exercise it).
    """

    media_timeline: list[list[str]]
    fetch_content_type: str
    fetch_payload: bytes
    click_log: list[tuple[float, float]] = field(default_factory=list)
    insert_log: list[str] = field(default_factory=list)
    closed: bool = False
    _poll_index: int = 0

    async def evaluate(self, expression: str) -> Any:
        if "composerFocusProbe" in expression:
            return {"present": True, "visible": True, "editable": True, "focused": True,
                    "empty": True, "events": ["focus", "focusin"]}
        if "composerInsertionExact" in expression:
            return bool(self.insert_log)
        if "composerPageState" in expression:
            return {"tile_count": 0}
        if READY_SELECTOR in expression and "agentChipOn" in expression:
            return json.dumps({"ready": True, "composer": True, "agentChipOn": False})
        if SUBMIT_ICON in expression and "find" in expression and "rect" not in expression.lower():
            return True
        if SUBMIT_ICON in expression and "getBoundingClientRect" in expression:
            return json.dumps({"x": 1.0, "y": 1.0})
        if AGENT_CLOSE_ICON in expression and "getBoundingClientRect" not in expression:
            return True
        if CREDITS_WARNING_SELECTOR in expression:
            return False
        if IMAGE_TILE_SELECTOR in expression and "getAttribute" in expression:
            idx = min(self._poll_index, len(self.media_timeline) - 1)
            ids = list(self.media_timeline[idx])
            self._poll_index += 1
            return json.dumps(ids)
        if "currentSrc" in expression:
            return "https://example-fake-signed-media.invalid/fake-media"
        if COMPOSER_SELECTOR in expression:
            return json.dumps({"x": 1.0, "y": 1.0})
        if "document.body.innerText" in expression:
            return ""
        if "credentials: 'include'" in expression:
            b64 = base64.b64encode(self.fetch_payload).decode("ascii")
            return json.dumps({"contentType": self.fetch_content_type, "data": b64})
        raise AssertionError(f"unexpected expression: {expression!r}")

    async def click_at(self, x: float, y: float) -> None:
        self.click_log.append((x, y))

    async def insert_text(self, text: str) -> None:
        self.insert_log.append(text)

    async def close(self) -> None:
        self.closed = True


class _AsyncReturn:
    def __init__(self, value: Any) -> None:
        self._value = value

    def __await__(self):
        async def _inner():
            return self._value

        return _inner().__await__()


def test_execute_rejects_html_evidence_via_the_real_default_fetch_path(tmp_path: Path) -> None:
    """Reproduces the actual incident end-to-end: a submit is dispatched,
    the result is uniquely correlated (one new media id appears), but the
    fetched 'evidence' is an HTML sign-in page. The driver must raise
    FlowAmbiguousResult -- not report "succeeded" with HTML saved as
    evidence -- and must never have written anything to the evidence dir.
    """
    link = _FullFakeCdpLink(
        media_timeline=[[], ["new-media-html-bug"]],
        fetch_content_type="text/html; charset=utf-8",
        fetch_payload=_HTML_SIGNIN_PAGE,
    )
    evidence_dir = tmp_path / "evidence"
    backend = FlowBrowserBackend(
        cdp_link_factory=lambda: _AsyncReturn(link),
        evidence_dir=evidence_dir,
        timeout_s=2.0,
        contract_poll_timeout_s=0.0,
        # Deliberately NOT overriding byte_fetcher: this exercises the real
        # production default-fetch path (_fetch_bytes_via_browser), unlike
        # every pre-existing synthetic test.
    )

    with pytest.raises(FlowAmbiguousResult, match="non-image Content-Type"):
        backend.execute("live-key-html-bug", {"kind": "flow_image", "prompt": "x"})

    assert link.closed is True  # the tab is still cleaned up on this failure path
    assert not list(evidence_dir.glob('*.bin'))


def test_execute_accepts_real_image_evidence_via_the_real_default_fetch_path(tmp_path: Path) -> None:
    """Same default-fetch path, but with a genuine PNG body -- proves the
    fix doesn't just reject everything; a real image still succeeds and is
    written to disk with the correct hash."""
    import hashlib

    link = _FullFakeCdpLink(
        media_timeline=[[], ["new-media-good"]],
        fetch_content_type="image/png",
        fetch_payload=_PNG,
    )
    evidence_dir = tmp_path / "evidence"
    backend = FlowBrowserBackend(
        cdp_link_factory=lambda: _AsyncReturn(link),
        evidence_dir=evidence_dir,
        timeout_s=2.0,
        contract_poll_timeout_s=0.0,
    )

    result = backend.execute("live-key-good", {"kind": "flow_image", "prompt": "x"})

    assert result["status"] == "succeeded"
    assert result["media_id"] == "new-media-good"
    evidence_path = Path(result["evidence_path"])
    assert evidence_path.read_bytes() == _PNG
    assert result["evidence_sha256"] == hashlib.sha256(_PNG).hexdigest()
    # 0600: evidence must never be group/other readable.
    assert (evidence_path.stat().st_mode & 0o777) == 0o600


@pytest.mark.parametrize("state,expected", [
    (("identified", "11111111-1111-4111-8111-111111111111"), "succeeded"),
    (("refused", None), "failed"),
    (("pending", None), "unknown"),
])
def test_scoped_submission_outcome_and_private_diagnostics(tmp_path, state, expected):
    class Scoped(_FullFakeCdpLink):
        def arm_create_capture(self):
            self.armed = True
        def create_capture_result(self):
            assert self.armed
            return state

    own = "11111111-1111-4111-8111-111111111111"
    link = Scoped(media_timeline=[[], [own, "another-tile"]], fetch_content_type="image/png", fetch_payload=_PNG)
    backend = FlowBrowserBackend(lambda: _AsyncReturn(link), tmp_path / "evidence", timeout_s=0.03, contract_poll_timeout_s=0)
    if expected == "unknown":
        with pytest.raises(FlowAmbiguousResult):
            backend.execute("test-key", {"kind": "flow_image", "prompt": "private-prompt"})
    else:
        result = backend.execute("test-key", {"kind": "flow_image", "prompt": "private-prompt"})
        assert result["status"] == expected
        if expected == "succeeded":
            assert result["media_id"] == own
            assert Path(result["evidence_path"]).read_bytes() == _PNG
    for path in (tmp_path / "evidence" / "diagnostics").glob("*.json"):
        data = path.read_text()
        assert own not in data and "private-prompt" not in data and "signed-media" not in data


def test_legacy_fallback_diagnostics_mark_low_confidence(tmp_path):
    link = _FullFakeCdpLink(media_timeline=[[], ["synthetic-media"]], fetch_content_type="image/png", fetch_payload=_PNG)
    backend = FlowBrowserBackend(lambda: _AsyncReturn(link), tmp_path, timeout_s=1, contract_poll_timeout_s=0)
    assert backend.execute("test-key", {"kind": "flow_image", "prompt": "x"})["status"] == "succeeded"
    diagnostic = next((tmp_path / "diagnostics").glob("attempt-*.json"))
    assert json.loads(diagnostic.read_text())["attribution_confidence"] == "low"
