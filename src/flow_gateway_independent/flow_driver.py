"""Real Flow (flow.google.com) image-generation driver, behind the existing
``BillingGateway`` backend seam (``execute(idempotency_key, payload) -> dict``).

Scope of this module, deliberately narrow (spec section 2.B / AC4, Slice 4):
one owner-configured Chrome profile, one in-flight submission at a time,
image generation only (``payload["kind"] == "flow_image"``), hard-capped at
exactly one image per call. Video generation, multi-account routing and the
budget/panel UI (spec Slice 2) are out of scope here.

Drives the live page over genuine Chrome DevTools Protocol (CDP) ``Input``
events -- ``Input.dispatchMouseEvent`` to focus/click, ``Input.insertText``
to type -- never a DOM ``.value =`` assignment or a JS ``.click()`` call.
``Runtime.evaluate`` is used only to *read* geometry/state (selector counts,
an element's bounding rect, which media ids are already on the page), never
to perform the submission itself.

Provenance note (spec section 2.E / AC11): ``studiowright``
(github.com/umutkocak/studiowright, MIT-licensed) was read, read-only, as
public prior art to confirm what "a result" looks like on this page (see
``docs/slice4_driver_plan.md``) and its own license file was inspected
on-host (MIT, compatible with the spec's allow-list). It is **not** taken as
a runtime dependency here: its installed selector module
(``studiowright.flow.selectors``) still pins the composer to
``flow-prompt-box``, which the live page no longer serves -- the owner
independently confirmed the current composer is
``flow-creative-agent-prompt-box [contenteditable=true]`` with its submit
control inside that same element, and that is the contract this module
hardcodes below. Wrapping the stale selector module would either silently
fail or (worse) misfire against the wrong element.

Never calls, mocks the response shape of, or pretends to call anything paid
except through the one real path in ``FlowBrowserBackend.execute`` -- and
even that path returns a clean, replayable ``{"status": "failed", ...}``
for every pre-submit refusal (nothing was sent, so nothing is ambiguous).
The *only* condition this module ever raises an exception for is a result
that remains genuinely ambiguous *after* a submit was actually dispatched;
``BillingGateway.submit`` (unmodified) turns any exception from the backend
into a durable UNKNOWN that is never auto-retried.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol

__all__ = [
    "FlowDriverError",
    "FlowAmbiguousResult",
    "FlowImageRequest",
    "FlowBrowserBackend",
    "CdpLink",
    "WebSocketCdpLink",
    "UiContract",
    "READY_SELECTOR",
    "COMPOSER_TAG",
    "COMPOSER_SELECTOR",
    "SUBMIT_ICON",
    "AGENT_CHIP_ON_SELECTOR",
    "AGENT_PANEL_TAG",
    "AGENT_CLOSE_ICON",
    "CREDITS_WARNING_SELECTOR",
    "IMAGE_TILE_SELECTOR",
]

# ---------------------------------------------------------------------------
# Selector contract -- confirmed live by the owner (see module docstring and
# docs/slice4_driver_plan.md). Written independently of any third-party
# selector module; only the generic, functional CSS idioms (``:has()``,
# an attribute selector for ``contenteditable``) are shared with any prior
# art, which is not an expression either side can claim ownership of.
# ---------------------------------------------------------------------------

#: Gate that turns "page open" into "page usable" on flow.google.com.
READY_SELECTOR = ".settings-trigger-button"
#: The live composer custom element (replaces the retired ``flow-prompt-box``).
COMPOSER_TAG = "flow-creative-agent-prompt-box"
COMPOSER_SELECTOR = f"{COMPOSER_TAG} [contenteditable='true']"
#: The composer's own send control -- a button carrying the Material
#: ``arrow_forward`` ligature, confirmed live inside the same element.
#: NOTE: Material ligature text is not expressible in *native* CSS (no
#: ``:contains``/``:text-is`` pseudo-class outside Playwright's own
#: selector engine, which this module does not use) -- this is found by a
#: short JS filter over ``<mat-icon>.textContent``, built by
#: ``_icon_button_js`` below, not by a CSS selector string.
SUBMIT_ICON = "arrow_forward"
#: A forced, un-closeable "agent decides what/how much to generate" surface
#: is a functional blocker, not a selector detail -- see
#: ``autonomous_agent_mode_blocks_bounded_submit`` below. Same ligature
#: caveat as ``SUBMIT_ICON``: found via JS, not a CSS selector string.
AGENT_CHIP_ON_SELECTOR = "button.agent-mode-chip.agent-mode-chip-checked"
AGENT_PANEL_TAG = "flow-agent-panel"
AGENT_CLOSE_ICON = "close"
#: A per-generation cost/credit warning Flow shows before a charge is made.
CREDITS_WARNING_SELECTOR = "button.prompt-warning-button"
IMAGE_TILE_SELECTOR = "flow-image-tile"
MEDIA_ID_ATTRIBUTE = "data-media-id"


def _icon_button_js(scope_selector: str, icon_name: str, *, mode: str) -> str:
    """A JS expression finding a ``<button>`` inside ``scope_selector`` whose
    own ``<mat-icon>`` ligature text equals ``icon_name``.

    ``mode="exists"`` returns a plain boolean (safe for ``returnByValue``).
    ``mode="rect"`` returns either ``null`` or a JSON *string* of
    ``{x, y}`` at the button's center -- deliberately pre-serialized with
    ``JSON.stringify`` here (not a bare object) for the same
    ``returnByValue`` reason the rest of this module already follows.
    """
    assert mode in ("exists", "rect")
    body = (
        "(() => {"
        f"const scope = document.querySelector({json.dumps(scope_selector)});"
        f"if (!scope) return {'false' if mode == 'exists' else 'null'};"
        "const btn = [...scope.querySelectorAll('button')].find(b => {"
        "const icon = b.querySelector('mat-icon');"
        f"return icon && icon.textContent.trim() === {json.dumps(icon_name)};"
        "});"
    )
    if mode == "exists":
        body += "return !!btn;})()"
    else:
        body += "if (!btn) return null; const r = btn.getBoundingClientRect();"
        body += "return JSON.stringify({x: r.x + r.width / 2, y: r.y + r.height / 2});})()"
    return body

#: Phrases observed to name a real, post-submit provider refusal. Kept as a
#: short, documented, extendable list rather than a single brittle string.
_REFUSAL_PHRASES = (
    "unusual activity",
    "необычная активность",
    "quota",
    "temporarily blocked",
    "try again later",
)


class FlowDriverError(Exception):
    """Base class for every error this module raises."""


class FlowAmbiguousResult(FlowDriverError):
    """The real-world outcome of a *dispatched* submit cannot be confidently
    determined (no new result appeared, more than one candidate appeared, or
    the page's response could not be parsed one way or the other).

    This is the ONLY exception type :meth:`FlowBrowserBackend.execute` ever
    raises. Every other failure path returns a definite
    ``{"status": "failed", ...}`` dict instead, because nothing was
    submitted in those cases and there is nothing ambiguous to record.
    """


@dataclass(frozen=True)
class FlowImageRequest:
    """Validated shape of ``payload`` for ``payload["kind"] == "flow_image"``."""

    prompt: str
    count: int = 1

    @staticmethod
    def from_payload(payload: dict[str, Any]) -> "FlowImageRequest":
        if payload.get("kind") != "flow_image":
            raise ValueError(f"unsupported payload kind: {payload.get('kind')!r} (only 'flow_image' is implemented)")
        prompt = payload.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("payload['prompt'] must be a non-empty string")
        count = payload.get("count", 1)
        if count != 1:
            # Hard MVP safety cap (owner-approved limit: exactly one image
            # per call). Rejected before anything touches the browser.
            raise ValueError(f"payload['count'] must be 1 for this driver (got {count!r})")
        return FlowImageRequest(prompt=prompt, count=1)


@dataclass(frozen=True)
class UiContract:
    """Result of a zero-spend read of the live page's selector contract."""

    ready: bool
    composer_present: bool
    submit_present: bool
    agent_mode_forced: bool
    detail: str


# ---------------------------------------------------------------------------
# CDP transport -- a minimal protocol so tests can inject a fake double that
# never opens a socket, while production uses a real CDP WebSocket link.
# ---------------------------------------------------------------------------


class CdpLink(Protocol):
    """The handful of CDP operations this driver needs from one page target."""

    async def evaluate(self, expression: str) -> Any:
        """Runtime.evaluate with returnByValue=True; read-only use only."""
        ...

    async def click_at(self, x: float, y: float) -> None:
        """A real Input.dispatchMouseEvent press+release pair at (x, y)."""
        ...

    async def insert_text(self, text: str) -> None:
        """A real Input.insertText into whatever element currently has focus."""
        ...

    async def close(self) -> None: ...


class WebSocketCdpLink:
    """Real CDP link: one WebSocket connection to one Chrome page target.

    Uses the stdlib for the plain-HTTP ``/json/*`` discovery endpoints and
    the ``websockets`` package (BSD-3-Clause; see ``LICENSES.md``) for the
    JSON-RPC-over-WebSocket protocol itself. No Playwright, no
    StudioWright runtime dependency.
    """

    def __init__(self, websocket: Any, *, target_id: str = "", debug_port: int = 0) -> None:
        self._ws = websocket
        self._next_id = 1
        self._lock = asyncio.Lock()
        self._target_id = target_id
        self._debug_port = debug_port

    @classmethod
    async def open_tab(cls, debug_port: int, url: str, *, timeout_s: float = 20.0) -> "WebSocketCdpLink":
        import websockets

        target_id = _http_json(f"http://127.0.0.1:{debug_port}/json/new?{urllib.parse.quote(url, safe='')}", method="PUT")[
            "id"
        ]
        deadline = time.time() + timeout_s
        ws_url = None
        while time.time() < deadline:
            for target in _http_json(f"http://127.0.0.1:{debug_port}/json/list"):
                if target.get("id") == target_id and target.get("webSocketDebuggerUrl"):
                    ws_url = target["webSocketDebuggerUrl"]
                    break
            if ws_url:
                break
            await asyncio.sleep(0.2)
        if ws_url is None:
            raise FlowAmbiguousResult(
                "opened a new CDP target but it never reported a webSocketDebuggerUrl "
                "before the timeout; cannot establish whether anything downstream happened"
            )
        websocket = await websockets.connect(ws_url, max_size=64 * 1024 * 1024)
        link = cls(websocket, target_id=target_id, debug_port=debug_port)
        await link._send("Page.enable")
        await link._wait_for_load(timeout_s=timeout_s, expected_url=url)
        return link

    async def _wait_for_load(self, *, timeout_s: float, expected_url: str) -> None:
        """Wait for ``document.readyState === 'complete'`` on a REAL document,
        not the transient ``about:blank`` document every new CDP target
        starts on. Checking readyState alone races: a brand-new target can
        report its initial blank document as already "complete" before
        Chrome has even started navigating to ``expected_url``, which would
        make every later selector probe silently run against the wrong page.

        Deliberately does NOT require the final hostname to equal
        ``expected_url``'s hostname: a same-origin product can legitimately
        bounce through an auth/consent redirect on a different host before
        landing. ``expected_url`` is accepted for a future, stricter check
        but is not currently compared.
        """
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            state = await self.evaluate(
                "JSON.stringify({readyState: document.readyState, isBlank: location.href === 'about:blank'})"
            )
            parsed = json.loads(state)
            if parsed["readyState"] == "complete" and not parsed["isBlank"]:
                return
            await asyncio.sleep(0.2)
        raise FlowAmbiguousResult(f"tab never reached a real, loaded document within {timeout_s}s")

    async def _send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        async with self._lock:
            call_id = self._next_id
            self._next_id += 1
            await self._ws.send(json.dumps({"id": call_id, "method": method, "params": params or {}}))
            while True:
                raw = await self._ws.recv()
                message = json.loads(raw)
                if message.get("id") == call_id:
                    if "error" in message:
                        raise FlowAmbiguousResult(f"CDP call {method} failed: {message['error']}")
                    return message.get("result", {})
                # Any other message is an unsolicited CDP event on this
                # target; this driver does not need event-stream handling
                # for the operations below, so it is simply discarded.

    async def evaluate(self, expression: str) -> Any:
        result = await self._send(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
        )
        exception_details = result.get("exceptionDetails")
        if exception_details:
            raise FlowAmbiguousResult(f"page evaluation raised: {exception_details}")
        return result.get("result", {}).get("value")

    async def click_at(self, x: float, y: float) -> None:
        for event_type in ("mousePressed", "mouseReleased"):
            await self._send(
                "Input.dispatchMouseEvent",
                {"type": event_type, "x": x, "y": y, "button": "left", "clickCount": 1},
            )

    async def insert_text(self, text: str) -> None:
        await self._send("Input.insertText", {"text": text})

    async def close(self) -> None:
        await self._ws.close()
        try:
            _http_json(f"http://127.0.0.1:{self._debug_port}/json/close/{self._target_id}")
        except Exception:
            pass  # best-effort tab cleanup; never masks the real outcome


def _http_json(url: str, *, method: str = "GET", timeout: float = 10.0) -> Any:
    request = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 -- fixed localhost CDP endpoint
        return json.loads(response.read().decode("utf-8"))


def _default_byte_fetcher(url: str) -> bytes:
    """Fetch a signed media URL's bytes directly (no browser round-trip needed)."""
    with urllib.request.urlopen(url, timeout=30) as response:  # noqa: S310 -- URL is the provider's own signed media link
        return response.read()


# ---------------------------------------------------------------------------
# The backend itself.
# ---------------------------------------------------------------------------

CdpLinkFactory = Callable[[], Awaitable[CdpLink]]
ByteFetcher = Callable[[str], bytes]


@dataclass
class FlowBrowserBackend:
    """Implements the ``execute(idempotency_key, payload) -> dict`` contract
    ``BillingGateway`` already calls; nothing in ``billing.py`` or
    ``idempotency.py`` changes to accept this backend.

    One instance per configured Chrome profile (spec AC3: exactly one for
    MVP). ``_profile_lock`` serialises every call through this instance --
    a real Chrome profile is already single-writer, and ``BillingGateway``
    itself only serialises *per idempotency key*, not across keys.
    """

    cdp_link_factory: CdpLinkFactory
    evidence_dir: Path
    timeout_s: float = 90.0
    byte_fetcher: ByteFetcher = field(default=_default_byte_fetcher)
    #: Bounded, zero-spend readiness poll before the contract check is
    #: trusted as final. A brand-new CDP target's first
    #: ``Runtime.evaluate`` can race Angular's first render pass on a real
    #: page -- gate1_probe.py's recon needed an explicit sleep for exactly
    #: this (see docs/slice4_driver_plan.md) -- so a single immediate
    #: "not ready" read is not yet trustworthy as "really not ready".
    #: This only adds patience to *detecting* readiness; it never bypasses
    #: a genuinely-not-ready page, and every poll here is a read-only
    #: selector-count probe, never an Input event.
    contract_poll_timeout_s: float = 8.0
    contract_poll_interval_s: float = 0.5
    _profile_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def execute(self, idempotency_key: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            request = FlowImageRequest.from_payload(payload)
        except ValueError as exc:
            # Nothing was attempted -- a clean, replayable failure, never UNKNOWN.
            return {"status": "failed", "reason": "invalid_payload", "detail": str(exc)}

        with self._profile_lock:
            return asyncio.run(self._execute_locked(idempotency_key, request))

    async def _execute_locked(self, idempotency_key: str, request: FlowImageRequest) -> dict[str, Any]:
        link = await self.cdp_link_factory()
        try:
            contract = await self._wait_for_ready_contract(link)
            if not contract.ready or not contract.composer_present or not contract.submit_present:
                return {
                    "status": "failed",
                    "reason": "flow_not_ready_or_selector_mismatch",
                    "detail": contract.detail,
                }
            if contract.agent_mode_forced:
                return {
                    "status": "failed",
                    "reason": "autonomous_agent_mode_blocks_bounded_submit",
                    "detail": (
                        "the page offers an autonomous-agent surface with no close control; "
                        "per-call cost/count cannot be guaranteed bounded to one image, so "
                        "nothing was submitted"
                    ),
                }

            cost_signal = await link.evaluate(
                f"document.querySelector({json.dumps(CREDITS_WARNING_SELECTOR)}) !== null"
            )
            if cost_signal:
                return {
                    "status": "failed",
                    "reason": "unbounded_or_unconfirmed_cost_warning_shown",
                    "detail": "the page itself raised a cost/credit warning before submit; refusing to proceed unattended",
                }

            baseline_ids = set(await self._collect_media_ids(link))
            submitted_at = time.time()

            await self._insert_prompt(link, request.prompt)
            await self._click_submit(link)

            outcome = await self._correlate_new_result(link, baseline_ids, submitted_at)
        finally:
            await link.close()

        if outcome["kind"] == "refused":
            return {"status": "failed", "reason": "generation_refused", "detail": outcome["detail"]}
        if outcome["kind"] == "ambiguous":
            raise FlowAmbiguousResult(outcome["detail"])

        media_id = outcome["media_id"]
        image_bytes = self.byte_fetcher(outcome["image_url"])
        digest = hashlib.sha256(image_bytes).hexdigest()
        self.evidence_dir.mkdir(parents=True, exist_ok=True)
        evidence_path = self.evidence_dir / f"{idempotency_key}-{media_id}.bin"
        evidence_path.write_bytes(image_bytes)
        evidence_path.chmod(0o600)

        return {
            "status": "succeeded",
            "media_id": media_id,
            "evidence_path": str(evidence_path),
            "evidence_sha256": digest,
            "evidence_bytes": len(image_bytes),
            "correlation": {
                "baseline_media_count": len(baseline_ids),
                "new_media_ids_observed": 1,
                "submitted_at": submitted_at,
                "confirmed_at": outcome["confirmed_at"],
            },
        }

    # -- zero-spend contract check ---------------------------------------

    async def _wait_for_ready_contract(self, link: CdpLink) -> UiContract:
        """Poll ``_check_contract`` until it reports ready, or
        ``contract_poll_timeout_s`` elapses -- whichever comes first.

        Every iteration is exactly the same read-only selector-count probe
        ``_check_contract`` already does; no Input event, no state change,
        nothing billed. Returns the *last* contract read either way, so a
        genuinely-not-ready/selector-drifted page still fails exactly as
        before, just not on a possibly-too-early first read.
        """
        deadline = time.time() + self.contract_poll_timeout_s
        contract = await self._check_contract(link)
        while not (contract.ready and contract.composer_present and contract.submit_present):
            if time.time() >= deadline:
                return contract
            await asyncio.sleep(self.contract_poll_interval_s)
            contract = await self._check_contract(link)
        return contract

    async def _check_contract(self, link: CdpLink) -> UiContract:
        probe = await link.evaluate(
            "JSON.stringify((() => {"
            f"const n = s => document.querySelectorAll(s).length;"
            f"return {{"
            f"ready: n({json.dumps(READY_SELECTOR)}) > 0,"
            f"composer: n({json.dumps(COMPOSER_SELECTOR)}) > 0,"
            f"agentChipOn: n({json.dumps(AGENT_CHIP_ON_SELECTOR)}) > 0"
            f"}};"
            "})())"
        )
        state = json.loads(probe)
        submit_present = bool(await link.evaluate(_icon_button_js(COMPOSER_TAG, SUBMIT_ICON, mode="exists")))
        agent_close_available = bool(
            await link.evaluate(_icon_button_js(AGENT_PANEL_TAG, AGENT_CLOSE_ICON, mode="exists"))
        )
        agent_forced = bool(state["agentChipOn"]) and not agent_close_available
        return UiContract(
            ready=bool(state["ready"]),
            composer_present=bool(state["composer"]),
            submit_present=submit_present,
            agent_mode_forced=agent_forced,
            detail=json.dumps({**state, "submit": submit_present, "agentCloseAvailable": agent_close_available}),
        )

    async def _collect_media_ids(self, link: CdpLink) -> list[str]:
        ids = await link.evaluate(
            "JSON.stringify([...document.querySelectorAll("
            f"{json.dumps(IMAGE_TILE_SELECTOR)} + ' [{MEDIA_ID_ATTRIBUTE}]'"
            ")].map(e => e.getAttribute('data-media-id')))"
        )
        return json.loads(ids) if ids else []

    # -- the only paid action: insert text, click submit, both via real
    #    Input events -- exactly once each, never retried internally -----

    async def _insert_prompt(self, link: CdpLink, prompt: str) -> None:
        rect = await link.evaluate(
            f"(() => {{const e = document.querySelector({json.dumps(COMPOSER_SELECTOR)});"
            "if (!e) return null; const r = e.getBoundingClientRect();"
            "return JSON.stringify({x: r.x + r.width / 2, y: r.y + r.height / 2});})()"
        )
        if rect is None:
            raise FlowAmbiguousResult("composer disappeared between the contract check and the click")
        point = json.loads(rect)
        await link.click_at(point["x"], point["y"])
        await link.insert_text(prompt)

    async def _click_submit(self, link: CdpLink) -> None:
        rect = await link.evaluate(_icon_button_js(COMPOSER_TAG, SUBMIT_ICON, mode="rect"))
        if rect is None:
            raise FlowAmbiguousResult(
                "submit button disappeared between the contract check and the click -- "
                "unknown whether a prior interaction already triggered it"
            )
        point = json.loads(rect)
        # Exactly one press+release pair is ever dispatched here, and this
        # whole method runs once per execute() call while holding
        # _profile_lock -- no internal retry path exists.
        await link.click_at(point["x"], point["y"])

    # -- correlation: must be the result of THIS submit, or UNKNOWN ------

    async def _correlate_new_result(
        self, link: CdpLink, baseline_ids: set[str], submitted_at: float
    ) -> dict[str, Any]:
        deadline = submitted_at + self.timeout_s
        while time.time() < deadline:
            current_ids = set(await self._collect_media_ids(link))
            new_ids = current_ids - baseline_ids

            body_text = (await link.evaluate("document.body.innerText.slice(0, 2000)")) or ""
            lowered = body_text.lower()
            if any(phrase in lowered for phrase in _REFUSAL_PHRASES):
                return {"kind": "refused", "detail": body_text[:500]}

            if len(new_ids) == 1:
                media_id = next(iter(new_ids))
                tile_selector = f"{IMAGE_TILE_SELECTOR} [{MEDIA_ID_ATTRIBUTE}=\"{media_id}\"]"
                loaded = await link.evaluate(
                    "(() => {const e = document.querySelector("
                    f"{json.dumps(tile_selector)}"
                    ");"
                    "if (!e) return null;"
                    "const src = e.currentSrc || e.src || '';"
                    "return src && !src.startsWith('data:') ? src : null;})()"
                )
                if loaded:
                    return {"kind": "succeeded", "media_id": media_id, "image_url": loaded, "confirmed_at": time.time()}
                # Tile exists but has no loaded image source yet -- still
                # running, keep polling rather than guessing.
            elif len(new_ids) > 1:
                # More than one new tile after exactly one submit of exactly
                # one image: correlation is not unique. Never guess which
                # one is "ours".
                return {
                    "kind": "ambiguous",
                    "detail": f"{len(new_ids)} new media ids appeared after one submit; cannot uniquely correlate",
                }

            await asyncio.sleep(2.0)

        return {
            "kind": "ambiguous",
            "detail": (
                f"no confirmable new result within {self.timeout_s}s of dispatching the submit; "
                "the real-world outcome (billed or not) cannot be determined from here"
            ),
        }
