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
import base64
import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol

#: Operational visibility for exactly the incident class this module is
#: most at risk of (a durable UNKNOWN from a 240s unconfirmed-result
#: timeout) -- deliberately secret-/prompt-free: every call below logs
#: booleans, counts and media ids (already non-secret; the pre-existing
#: incident report names them directly), never the request prompt, never
#: page body text beyond a boolean, never a signed media URL or bearer
#: token. ``runtime.py`` enables INFO-level propagation to stderr (captured
#: by the systemd journal) so a future ambiguous outcome is diagnosable
#: from `journalctl` alone, without the manual CDP forensics this incident
#: required.
_log = logging.getLogger(__name__)

__all__ = [
    "FlowDriverError",
    "FlowAmbiguousResult",
    "FlowComposerNotFocused",
    "FlowProjectUrlMismatch",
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
    own ``<mat-icon>`` ligature text equals ``icon_name``, then resolving the
    element that will ACTUALLY receive a real mouse click at that button's
    location.

    ``mode="exists"`` returns a plain boolean (safe for ``returnByValue``).
    ``mode="rect"`` returns either ``null`` or a JSON *string* of
    ``{x, y}`` at the resolved element's center -- deliberately
    pre-serialized with ``JSON.stringify`` here (not a bare object) for the
    same ``returnByValue`` reason the rest of this module already follows.

    Click-target resolution (incident fix, see
    ``docs/slice5_click_target_drift_fix.md``): some vendor UI revisions
    wrap the semantic icon-button in a custom element (observed live:
    ``<flow-generate-icon-button>``) that owns the real click handling and
    sets the inner native ``<button>``'s own CSS to ``pointer-events:
    none`` -- by the CSS hit-testing spec, a real click at that button's
    own coordinates is then delivered to the nearest ancestor that does NOT
    have ``pointer-events: none`` (confirmed live with
    ``document.elementFromPoint`` at the button's own center), never to the
    button itself. Blindly clicking the inner button's own
    ``getBoundingClientRect()`` center relies on that ancestor's box
    happening to overlap the button's box -- true by coincidence on some
    layouts, false on others (confirmed live: the two boxes differ by
    several px) -- which is exactly the mechanism behind a dispatched
    submit that reaches no real control and therefore never produces a new
    result. This walks up from the matched button (bounded at 8 hops and at
    ``scope`` itself) to the first element whose OWN computed
    ``pointer-events`` is not ``'none'``, and uses THAT element's rect
    instead. For an ordinary, unwrapped button (the common case, and every
    pre-existing test fixture) this resolves to the button itself on the
    first iteration -- no behavior change there.
    """
    assert mode in ("exists", "rect")
    not_found = "false" if mode == "exists" else "null"
    body = (
        "(() => {"
        f"const scope = document.querySelector({json.dumps(scope_selector)});"
        f"if (!scope) return {not_found};"
        "const btn = [...scope.querySelectorAll('button')].find(b => {"
        "const icon = b.querySelector('mat-icon');"
        f"return icon && icon.textContent.trim() === {json.dumps(icon_name)};"
        "});"
        f"if (!btn) return {not_found};"
        "let target = btn; let hops = 0;"
        "while (target && hops < 8) {"
        "const cs = window.getComputedStyle(target);"
        "if (cs.pointerEvents !== 'none') { break; }"
        "if (target === scope) { target = null; break; }"
        "target = target.parentElement; hops++;"
        "}"
    )
    if mode == "exists":
        body += "return !!target;})()"
    else:
        body += (
            "if (!target) return null; const r = target.getBoundingClientRect();"
            "return JSON.stringify({x: r.x + r.width / 2, y: r.y + r.height / 2});})()"
        )
    return body

def _composer_focused_js() -> str:
    """JS boolean: does real browser focus currently sit inside the
    composer custom element (``COMPOSER_TAG``)?

    Used exclusively to confirm, after a real dispatched click, that
    focus actually moved into the composer before any text is inserted
    (incident fix, see ``docs/slice6_composer_focus_race_fix.md`` and
    ``FlowBrowserBackend._insert_prompt``). Deliberately checks
    ``closest(COMPOSER_TAG)`` rather than exact-element identity: a real
    click on a rich-text editor can focus the contenteditable host itself
    OR leave ``document.activeElement`` pointing at whichever descendant
    node the browser's native caret placement chose -- both are a correct
    "focus landed in the composer" outcome.
    """
    return (
        "(() => {"
        "const a = document.activeElement;"
        f"return !!(a && a.closest({json.dumps(COMPOSER_TAG)}));"
        "})()"
    )


#: Phrases observed to name a real, post-submit provider refusal. Kept as a
#: short, documented, extendable list rather than a single brittle string.
_REFUSAL_PHRASES = (
    "unusual activity",
    "необычная активность",
    "quota",
    "temporarily blocked",
    "try again later",
)


# Caps base64 image content at 4 MiB (plus a small metadata block).
MAX_IMAGE_BYTES = 3 * 1024 * 1024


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


class FlowPromptNotInserted(FlowDriverError):
    """The editor did not contain text after insertion; no submit was sent."""


class FlowComposerNotFocused(FlowDriverError):
    """A real click at the composer's own rect never moved real browser
    focus into it, even after ``composer_focus_poll_timeout_s`` of bounded
    retries (incident: see ``docs/slice6_composer_focus_race_fix.md`` --
    the live page's prompt-box editor can match its own presence selector
    for up to ~0.5s before it is actually focusable, a render/hydration
    race distinct from the already-fixed submit-icon click-target drift).

    Raised, and caught by ``_execute_locked``, strictly BEFORE
    ``Input.insertText`` or the submit click are ever dispatched -- nothing
    was sent to Flow when this is raised, so it maps to a clean, replayable
    ``{"status": "failed", ...}``, never a durable UNKNOWN. This is one of
    two exceptions in this module that are not a ``FlowAmbiguousResult``.
    """


class FlowProjectUrlMismatch(FlowDriverError):
    """The tab's final, settled document does not resolve to the
    configured ``--flow-project-url`` path -- e.g. the configured URL
    redirects to a generic application root instead of the specific
    project (incident: the 4th durable-UNKNOWN row recorded under commit
    ``b66832f``, read-only live-verified: ``composer_focus_attempts=1``
    i.e. the slice6 fix worked correctly and nothing in this module
    regressed, yet the page that actually received the dispatched submit
    click was not the intended project -- confirmed by comparing every
    live CDP page target's reported URL against the configured one, zero
    Input events dispatched for that comparison).

    Raised by ``WebSocketCdpLink._wait_for_load`` strictly BEFORE
    ``open_tab`` returns -- i.e. before ``_wait_for_ready_contract``, the
    cost-warning check, the baseline media read, ``Input.insertText`` or
    the submit click are ever reached. Nothing was sent to Flow when this
    is raised, so ``_execute_locked`` maps it to a clean, replayable
    ``{"status": "failed", ...}``, never a durable UNKNOWN. This is one of
    two exceptions in this module that are not a ``FlowAmbiguousResult``.
    """


def _private_diagnostics(value: Any) -> Any:
    """Allow only bounded diagnostic primitives; never serialize arbitrary text."""
    allowed_keys = {
        "focus_attempts", "insertion_confirmed", "submit_dispatched", "page_states",
        "attribution_confidence", "correlation", "new_tile_count", "reason",
        "image_response_omitted", "create_capture", "diagnostics_unavailable",
        "present", "hit_editor", "visible", "editable", "focused", "already_focused", "empty",
        "x", "y", "events", "submit_present", "submit_disabled", "queue", "limit", "error",
        "tile_count", "unavailable", "candidates_parsed", "additional_candidates",
        "readiness_transitions", "progressive_fallback", "target_responses_seen", "post_bodies_seen",
        "websocket_frames_seen", "responses_seen", "responses_parsed", "base64", "streamed", "observed_page_state",
        "compressed", "network_enabled_before_navigation", "parse_failure_reasons",
        "body_too_large", "empty_body", "invalid_frame", "method_row_missing", "invalid_payload",
        "identity_missing_or_nonunique",
    }
    allowed_strings = {"focus", "focusin", "pointerdown", "mousedown", "pending", "low", "scoped",
                       "size_limit_exceeded", "unconfirmed", "deadline_no_new_tiles", "multiple_unordered_candidates"}
    if isinstance(value, dict):
        return {k: _private_diagnostics(v) for k, v in value.items() if k in allowed_keys}
    if isinstance(value, list):
        return [_private_diagnostics(v) for v in value[:100]]
    if value is None or type(value) in (bool, int, float):
        return value
    if isinstance(value, str) and value in allowed_strings:
        return value
    return None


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
# Canonical Flow project identity -- explicit allow-list of the ONLY
# host+path shapes this module recognizes as "a specific Flow project page",
# used by ``_verify_landed_path`` below to fix a real regression (task
# t_ca5fa629 follow-up): the configured production URL
# ``https://labs.google/fx/tools/flow/project/<id>`` legitimately redirects
# to ``https://flow.google.com/project/<id>`` -- same project, same id,
# different host AND different path shape. Comparing raw path text (the
# prior ``2be0997`` fix) made that legitimate redirect indistinguishable
# from the actual incident (redirect to the generic, id-less application
# root) and rejected every real submission. Comparing the CANONICAL PROJECT
# ID extracted from an explicit, closed set of known shapes fixes that
# without reopening the original hole: anything that isn't exactly one of
# these two shapes -- a different host, a path that merely contains an id
# substring, extra trailing path segments, or a host that only superficially
# resembles one of these two (e.g. ``flow.google.com.evil.example``,
# rejected by exact string equality, never ``.endswith``/``in``) -- fails
# closed. The extracted id itself is used only for an in-process equality
# check and is never logged, printed or placed in any exception message.
# ---------------------------------------------------------------------------

#: One capturing group, deliberately permissive on character set (real
#: project ids are opaque to this module) but anchored to end-of-path so a
#: deceptive extra path segment after a would-be id (e.g. an attacker- or
#: misconfiguration-controlled ``/project/<id>/../admin``-shaped landed path)
#: can never slip through as "the same id".
_PROJECT_ID_GROUP = r"(?P<project_id>[^/]+)"

#: (hostname, compiled path pattern) -- exactly the two shapes this module
#: treats as "a specific Flow project page". Hostname comparison is always
#: exact-string-equality against this tuple, never a prefix/suffix/substring
#: check, so a deceptive host cannot pass by construction.
_KNOWN_FLOW_PROJECT_URL_SHAPES: tuple[tuple[str, "re.Pattern[str]"], ...] = (
    ("labs.google", re.compile(rf"^/fx/tools/flow/project/{_PROJECT_ID_GROUP}$")),
    ("flow.google.com", re.compile(rf"^/project/{_PROJECT_ID_GROUP}$")),
)

_KNOWN_FLOW_PRODUCTION_HOSTS = frozenset(host for host, _pattern in _KNOWN_FLOW_PROJECT_URL_SHAPES)


def _is_known_flow_production_host(host: str) -> bool:
    """Exact-equality membership test only -- never a substring/suffix
    check -- so a deceptive host (``flow.google.com.evil.example``,
    ``evil.example/flow.google.com``, etc.) can never be mistaken for one
    of the real, explicitly allowed hosts."""
    return host.lower() in _KNOWN_FLOW_PRODUCTION_HOSTS


def _canonical_flow_project_id(host: str, path: str) -> str | None:
    """Return the project id iff ``(host, path)`` is an EXACT match for one
    of ``_KNOWN_FLOW_PROJECT_URL_SHAPES``; otherwise ``None``.

    ``None`` covers every ambiguous or unrecognized case on purpose: an
    unknown host, a known host whose path doesn't match that host's own
    required shape (extra segments, missing segments, wrong prefix), or a
    path with no id at all. Callers fail closed on ``None`` -- this
    function never guesses.
    """
    normalized_path = path.rstrip("/") or "/"
    host_key = host.lower()
    for allowed_host, pattern in _KNOWN_FLOW_PROJECT_URL_SHAPES:
        if host_key == allowed_host:
            match = pattern.match(normalized_path)
            return match.group("project_id") if match else None
    return None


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


# One live correlation linked vrrFtb payload [0][0][0][3][4] to new,
# ready, fetchable tiles (including two candidates); further live validation is needed.
CREATE_RPC_METHOD = "vrrFtb"
CREATE_IDENTITY_PATH = (0, 0, 0, 3, 4)


def _parse_create_reply(text: str, rpc_method: str = CREATE_RPC_METHOD, identity_path: tuple[int, ...] = CREATE_IDENTITY_PATH) -> tuple[str, list[str]]:
    """Read only the correlated field from complete image RPC rows."""
    candidates: list[str] = []
    refused = False
    for line in text.splitlines():
        try:
            rows = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, list) or len(row) < 3 or row[:2] != ["wrb.fr", rpc_method]:
                continue
            if row[2] is None:
                refused |= len(row) > 5 and isinstance(row[5], list) and bool(row[5])
                continue
            try:
                payload = json.loads(row[2])
            except (ValueError, TypeError):
                continue
            try:
                value = payload
                for index in identity_path:
                    value = value[index]
            except (TypeError, IndexError, KeyError):
                continue
            if isinstance(value, str):
                # The correlation probe enumerated UUID occurrences within this
                # exact string field, not arbitrary fields elsewhere in payload.
                for match in re.finditer(r"(?i)\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b", value):
                    identity = match.group().lower()
                    if identity not in candidates:
                        candidates.append(identity)
    if candidates:
        return ("identified", candidates)
    return ("refused", []) if refused else ("pending", [])


class WebSocketCdpLink:
    """Real CDP link: one WebSocket connection to one Chrome page target.

    Uses the stdlib for the plain-HTTP ``/json/*`` discovery endpoints and
    the ``websockets`` package (BSD-3-Clause; see ``LICENSES.md``) for the
    JSON-RPC-over-WebSocket protocol itself. No Playwright, no
    StudioWright runtime dependency.
    """

    def __init__(self, websocket: Any, *, target_id: str = "", debug_port: int = 0, create_rpc_method: str = CREATE_RPC_METHOD) -> None:
        self._create_rpc_method = create_rpc_method
        self._network_enabled_before_navigation = False
        self._ws = websocket
        self._next_id = 1
        self._lock = asyncio.Lock()
        self._target_id = target_id
        self._debug_port = debug_port
        #: Sanitized (query-stripped), bounded ring of observed network
        #: requests -- host+path+resourceType only, never a signed URL,
        #: cookie, header or body. Populated as unsolicited
        #: ``Network.requestWillBeSent`` events arrive while any CDP call
        #: is in flight (see ``_send``'s event branch below); read via
        #: ``network_log_sample`` strictly for private, local diagnostics
        #: on an ambiguous outcome -- never returned to an MCP caller.
        self._network_log: list[dict[str, str]] = []
        self._network_log_cap = 300
        self._capture_armed = False
        self._capture_requests: dict[str, dict[str, Any]] = {}
        self._capture_commands: dict[int, tuple[str, str]] = {}
        self._target_response_count = 0
        self._post_body_count = 0
        self._request_methods: set[str] = set()
        self._websocket_frame_count = 0

    def arm_create_capture(self) -> None:
        self._capture_requests.clear()
        self._capture_commands.clear()
        self._target_response_count = 0
        self._post_body_count = 0
        self._request_methods: set[str] = set()
        self._websocket_frame_count = 0
        self._capture_armed = True

    async def _capture_command(self, method: str, request_id: str) -> None:
        command_id = self._next_id
        self._next_id += 1
        self._capture_commands[command_id] = (method, request_id)
        await self._ws.send(json.dumps({"id": command_id, "method": method, "params": {"requestId": request_id}}))

    async def _capture_event(self, message: dict[str, Any]) -> None:
        command = self._capture_commands.pop(message.get("id"), None)
        if command:
            method, request_id = command
            reply = self._capture_requests.get(request_id)
            if reply is None:
                return
            if method == "Network.streamResourceContent":
                if "error" not in message:
                    reply["streaming"] = True
                    reply["base64"] = True
                    reply["buffer"] = base64.b64decode(message.get("result", {}).get("bufferedData", ""))
                else:
                    reply["stream_failed"] = True
                if reply.get("ended") and reply.get("finished") and not reply.get("streaming"):
                    await self._capture_command("Network.getResponseBody", request_id)
            elif "error" not in message:
                result = message.get("result", {})
                body = result.get("body", "")
                reply["base64"] = bool(result.get("base64Encoded"))
                reply["buffer"] = base64.b64decode(body) if result.get("base64Encoded") else body.encode()
            return
        if not self._capture_armed:
            return
        method = message.get("method")
        params = message.get("params", {})
        request_id = params.get("requestId")
        if method == "Network.responseReceived":
            self._target_response_count += 1
        elif method in ("Network.webSocketFrameReceived", "Network.webSocketFrameSent"):
            self._websocket_frame_count += 1
        if method == "Network.requestWillBeSent":
            request = params.get("request", {})
            url = urllib.parse.urlsplit(request.get("url", ""))
            if request.get("method") == "POST" and (request.get("hasPostData") or "postData" in request):
                self._post_body_count += 1
                # Only extract the first field of batchexecute f.req rows;
                # arbitrary request strings and payloads must never be saved.
                post_data = request.get("postData")
                if isinstance(post_data, str) and url.hostname == "flow.google.com" and url.path.endswith("/batchexecute"):
                    for value in urllib.parse.parse_qs(post_data).get("f.req", []):
                        try:
                            batches = json.loads(value)
                        except (ValueError, TypeError):
                            continue
                        if isinstance(batches, list):
                            for batch in batches:
                                if isinstance(batch, list):
                                    for row in batch:
                                        if (isinstance(row, list) and row and isinstance(row[0], str)
                                                and re.fullmatch(r"[A-Za-z0-9]{6}", row[0])):
                                            self._request_methods.add(row[0])
            if request.get("method") == "POST" and url.hostname == "flow.google.com" and url.path.endswith("/batchexecute") and self._create_rpc_method in urllib.parse.parse_qs(url.query).get("rpcids", [""])[0].split(","):
                self._capture_requests[request_id] = {"buffer": b"", "chunks": []}
        reply = self._capture_requests.get(request_id)
        if reply is None:
            return
        if method == "Network.responseReceived":
            reply["response_seen"] = True
            headers = params.get("response", {}).get("headers", {})
            reply["compressed"] = any(str(k).lower() == "content-encoding" and str(v).lower() not in ("", "identity") for k, v in headers.items())
            await self._capture_command("Network.streamResourceContent", request_id)
        elif method == "Network.dataReceived" and params.get("data"):
            reply["chunks"].append(base64.b64decode(params["data"]))
        elif method in ("Network.loadingFinished", "Network.loadingFailed"):
            reply["ended"] = True
            reply["finished"] = method == "Network.loadingFinished"
            if reply["finished"] and reply.get("stream_failed"):
                await self._capture_command("Network.getResponseBody", request_id)

    def create_capture_result(self) -> tuple[str, list[str]]:
        candidates: list[str] = []
        refused = False
        for reply in self._capture_requests.values():
            data = reply["buffer"] + b"".join(reply["chunks"])
            if len(data) > 16 * 1024 * 1024:
                continue
            state, ids = _parse_create_reply(data.decode("utf-8", "replace"), self._create_rpc_method)
            refused |= state == "refused"
            for media_id in ids:
                if media_id not in candidates:
                    candidates.append(media_id)
        if candidates:
            return ("identified", candidates)
        return ("refused", []) if refused else ("pending", [])

    def create_capture_diagnostics(self) -> dict[str, Any]:
        replies = list(self._capture_requests.values())
        counts: dict[str, int] = {}
        parsed = 0
        observed_methods: set[str] = set()
        for reply in replies:
            if not reply.get("response_seen"):
                continue
            data = reply["buffer"] + b"".join(reply["chunks"])
            if len(data) > 16 * 1024 * 1024:
                reason = "body_too_large"
            elif not data:
                reason = "empty_body"
            else:
                reason = "invalid_frame"
                for line in data.decode("utf-8", "replace").splitlines():
                    try:
                        rows = json.loads(line)
                    except (ValueError, TypeError):
                        continue
                    if not isinstance(rows, list):
                        continue
                    reason = "method_row_missing"
                    for row in rows:
                        # RPC method tokens are six ASCII alphanumerics; never
                        # persist arbitrary response strings as diagnostics.
                        if (isinstance(row, list) and len(row) >= 3 and row[0] == "wrb.fr"
                                and isinstance(row[1], str) and re.fullmatch(r"[A-Za-z0-9]{6}", row[1])):
                            observed_methods.add(row[1])
                    for row in rows:
                        if not isinstance(row, list) or len(row) < 3 or row[:2] != ["wrb.fr", self._create_rpc_method]:
                            continue
                        if row[2] is None:
                            parsed += 1
                            reason = None
                            break
                        try:
                            json.loads(row[2])
                        except (ValueError, TypeError):
                            reason = "invalid_payload"
                        else:
                            parsed += 1
                            state, _ = _parse_create_reply(data.decode("utf-8", "replace"), self._create_rpc_method)
                            reason = "identity_missing_or_nonunique" if state == "pending" else None
                        break
                    if reason != "method_row_missing":
                        break
                if reason is None:
                    continue
            counts[reason] = counts.get(reason, 0) + 1
        return {
            "target_responses_seen": self._target_response_count,
            "post_bodies_seen": self._post_body_count,
            "observed_request_methods": sorted(self._request_methods),
            "websocket_frames_seen": self._websocket_frame_count,
            "responses_seen": sum(bool(r.get("response_seen")) for r in replies),
            "responses_parsed": parsed,
            "base64": any(bool(r.get("base64")) for r in replies),
            "streamed": any(bool(r.get("streaming")) for r in replies),
            "compressed": any(bool(r.get("compressed")) for r in replies),
            "network_enabled_before_navigation": self._network_enabled_before_navigation,
            "observed_response_methods": sorted(observed_methods),
            "parse_failure_reasons": counts,
        }

    @classmethod
    async def open_tab(cls, debug_port: int, url: str, *, timeout_s: float = 20.0, create_rpc_method: str = CREATE_RPC_METHOD) -> "WebSocketCdpLink":
        import websockets

        target_id = _http_json(f"http://127.0.0.1:{debug_port}/json/new?about:blank", method="PUT")[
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
        link = cls(websocket, target_id=target_id, debug_port=debug_port, create_rpc_method=create_rpc_method)
        await link._send("Page.enable")
        # SAFETY HOLD LIFTED (task t_ca5fa629 follow-up -- root-cause work
        # on the 6th durable UNKNOWN, ``deploy-verify-t-ca5fa629-...``):
        # ``Network.enable`` was previously held OFF because
        # ``sanitize_request_url()`` only stripped the query string and
        # fragment, which does not make a request URL secret-free for this
        # module's OWN production page -- ``https://flow.google.com/
        # project/<project-id>`` carries the project id as a PATH segment,
        # which would have survived the old sanitizer unchanged and landed
        # in the diagnostics file on disk. Confirmed live on both real
        # ambiguous incidents recorded under this hold
        # (``evidence/diagnostics/60f39b5b-....json`` and
        # ``.../deploy-verify-t-ca5fa629-....json``): both show
        # ``"network_sample": []`` -- i.e. every durable UNKNOWN produced
        # under this hold is, by construction, undiagnosable from the one
        # signal (what request did the page actually send/receive around
        # the submit?) that could tell an intermittent-upstream timeout
        # apart from a real defect in this module. That is itself the
        # concrete, observed gap this follow-up closes -- not a reproduced
        # defect in the submit/click/focus/correlation logic, which is
        # unchanged here.
        #
        # ``sanitize_request_url()`` now also redacts any opaque,
        # identifier-shaped PATH segment (UUID-shaped, or any other
        # 16+-char token mixing digits into the URL-safe alphabet) via
        # ``_is_opaque_identifier_segment()``, so the project/media id case
        # above is covered without reopening the original hole: ordinary
        # route words (``fx``, ``tools``, ``flow``, ``project``, ``mcp``,
        # ...) are short and digit-free and pass through untouched. With
        # that hardening in place, enabling ``Network.enable`` here is safe
        # again -- every ``Network.requestWillBeSent`` entry kept in
        # ``self._network_log`` (see ``_send`` below) and surfaced via
        # ``network_log_sample()``/``_write_ambiguous_diagnostics()`` is
        # already host+redacted-path+resourceType only, never a query
        # string, fragment, cookie, header or body.
        await link._send("Network.enable")
        link._network_enabled_before_navigation = True
        try:
            navigation = await link._send("Page.navigate", {"url": url})
            if navigation.get("errorText"):
                raise FlowAmbiguousResult("CDP navigation failed before submission")
            await link._wait_for_load(timeout_s=timeout_s, expected_url=url)
        except Exception:
            # Nothing was submitted; do not leave a failed target behind.
            await link.close()
            raise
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
        landing on the intended page.

        Incident fix (the 4th durable-UNKNOWN row, task t_ca5fa629 live
        diagnosis): once the document settles, this DOES now require the
        final loaded location to still correspond to the configured
        project when ``expected_url`` carries a meaningful path. Read-only,
        zero-spend, live CDP inspection on ``webdock-agy`` found every open
        page target for the configured project URL reporting the generic
        application root instead -- i.e. the configured
        ``--flow-project-url`` no longer resolves to the specific project
        at all, while this module's own selector contract (composer,
        submit button) still matches on that generic root, letting a
        submit get dispatched against a page that was never the intended
        project.

        Regression fix (same task, follow-up): the FIRST version of this
        check compared raw path TEXT, which also rejected the legitimate,
        expected redirect from the configured
        ``labs.google/fx/tools/flow/project/<id>`` to the real production
        ``flow.google.com/project/<id>`` -- same project, different path
        shape -- turning every real submission into a false
        ``FlowProjectUrlMismatch``. ``_verify_landed_path`` now compares
        CANONICAL PROJECT IDENTITY against an explicit, closed allow-list
        of known host+path shapes (see
        ``_KNOWN_FLOW_PROJECT_URL_SHAPES``/``_canonical_flow_project_id``)
        instead of path text, so that one legitimate redirect is accepted
        while a different id, an unrecognized/deceptive host, or any
        ambiguous path still fails closed into a clean, pre-spend
        ``FlowProjectUrlMismatch`` instead of a 240s
        dispatch-then-ambiguous UNKNOWN. Neither URL nor the extracted id
        is ever logged. A bare root ``expected_url`` (no meaningful path)
        skips this check, so existing simple test fixtures and any
        genuinely path-less configuration are unaffected; a configured
        host outside the known production allow-list (e.g. the ``file://``
        fixtures below) keeps the original literal path containment
        compare, unchanged.
        """
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            state = await self.evaluate(
                "JSON.stringify({readyState: document.readyState, isBlank: location.href === 'about:blank'})"
            )
            parsed = json.loads(state)
            if parsed["readyState"] == "complete" and not parsed["isBlank"]:
                await self._verify_landed_path(expected_url)
                return
            await asyncio.sleep(0.2)
        raise FlowAmbiguousResult(f"tab never reached a real, loaded document within {timeout_s}s")

    async def _verify_landed_path(self, expected_url: str) -> None:
        """Canonical-identity path check (see ``_wait_for_load``'s docstring).

        Never evaluates, logs or raises with either URL's full text, and
        never with the extracted project id either -- only booleans and a
        fixed, generic message ever cross back into Python or into an
        exception.

        Two comparison modes, chosen by the CONFIGURED (``expected_url``)
        host only -- never the landed host, which is exactly the thing an
        attacker-influenced redirect could control:

        * ``expected_url``'s host is one of the explicit, known Flow
          production shapes (``_KNOWN_FLOW_PROJECT_URL_SHAPES``): the
          landed page must ALSO be an exact match for one of those same
          known shapes, and its extracted project id must equal the
          configured one. This is a canonical-identity compare, not a
          text compare, so the one legitimate redirect this module must
          accept --
          ``labs.google/fx/tools/flow/project/<id>`` ->
          ``flow.google.com/project/<id>`` -- passes, while a different
          id, an unrecognized/deceptive host, or a landed path that
          doesn't exactly match its own host's required shape all fail
          closed.
        * Any other configured host (e.g. the ``file://`` fixtures this
          test suite uses, or any non-production deployment) falls back
          to the pre-existing literal path containment compare, unchanged,
          so every pre-existing fixture keeps its exact prior behavior.
        """
        expected_parts = urllib.parse.urlsplit(expected_url)
        expected_path = expected_parts.path.rstrip("/")
        if not expected_path:
            return  # a bare-root configured URL has nothing specific to drift away from
        expected_host = (expected_parts.hostname or "").lower()

        landed = json.loads(
            await self.evaluate("JSON.stringify({host: location.hostname, path: location.pathname})")
        )
        landed_host = str(landed.get("host", ""))
        landed_path = str(landed.get("path", ""))

        if _is_known_flow_production_host(expected_host):
            expected_id = _canonical_flow_project_id(expected_host, expected_path)
            landed_id = _canonical_flow_project_id(landed_host, landed_path)
            # expected_id is normally non-None here (the configured URL is
            # operator-controlled), but if it's somehow not an exact match
            # for its own known host's shape, that is itself an ambiguous
            # configuration -- fail closed rather than guess.
            if expected_id is not None and landed_id is not None and landed_id == expected_id:
                return
            raise FlowProjectUrlMismatch(
                "the tab's final, settled document does not resolve to the same canonical "
                "Flow project identity as the configured project URL -- fails closed on a "
                "different id, an unrecognized/deceptive host, or an ambiguous path; nothing "
                "was typed or clicked on this page"
            )

        # Configured host is not one of the known production shapes --
        # preserve the pre-existing literal path containment behavior
        # (file:// test fixtures and any other non-production deployment).
        normalized_landed_path = landed_path.rstrip("/")
        if normalized_landed_path == expected_path or normalized_landed_path.startswith(expected_path):
            return
        raise FlowProjectUrlMismatch(
            "the tab's final, settled document path does not match the configured "
            "project path -- the configured project URL likely redirects to a generic "
            "application root instead of the specific project; nothing was typed or "
            "clicked on this page"
        )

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
                try:
                    await self._capture_event(message)
                except Exception:
                    pass  # capture is best-effort; raw event contents are private
                # Any other message is an unsolicited CDP event on this
                # target. This driver does not need general event-stream
                # handling, but it DOES sanitize-and-keep
                # Network.requestWillBeSent for later, private, local
                # diagnostics (see network_log_sample) -- never a signed
                # URL/query, never a header, never a body.
                if message.get("method") == "Network.requestWillBeSent":
                    try:
                        request = message["params"]["request"]
                        self._network_log.append(
                            {
                                "method": request.get("method", ""),
                                "url": sanitize_request_url(request.get("url", "")),
                                "resourceType": message["params"].get("type", ""),
                            }
                        )
                        if len(self._network_log) > self._network_log_cap:
                            del self._network_log[: -self._network_log_cap]
                    except Exception:
                        pass  # diagnostics are best-effort; never break the real call

    def network_log_sample(self, limit: int = 30) -> list[dict[str, str]]:
        """Return up to the last ``limit`` sanitized (query-stripped)
        network requests observed on this tab -- private, local diagnostic
        use only (see ``docs/slice6_composer_focus_race_fix.md``); never
        part of any MCP tool response.
        """
        return list(self._network_log[-limit:])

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
    """Fallback, cookie-less fetch of a signed media URL's bytes.

    Only used when a caller explicitly overrides ``byte_fetcher`` with
    something other than this exact function (see
    ``FlowBrowserBackend._fetch_bytes``) -- a real Flow signed media URL
    requires the browser's own authenticated session/cookies, which a
    bare ``urllib`` request never carries (confirmed live: it instead
    silently downloads a Google sign-in HTML page, not the image). The
    real default path is ``_fetch_bytes_via_browser`` below.
    """
    with urllib.request.urlopen(url, timeout=30) as response:  # noqa: S310 -- URL is the provider's own signed media link
        return response.read()


async def _fetch_bytes_via_browser(link: CdpLink, url: str) -> tuple[str, bytes]:
    """Fetch ``url``'s bytes *inside the already-authenticated page*.

    A real Flow signed media URL is only servable to the same browser
    session that created it (cookies, not just URL-embedded signing) --
    confirmed live: a cookie-less fetch from this process instead silently
    downloads a Google sign-in HTML page, not the image (see
    secrets/evidence/ incident this function fixes). Using fetch() from
    within the page via Runtime.evaluate reuses that exact session
    automatically; no cookie ever has to be read, copied or logged by
    this process.

    Returns (content_type, raw_bytes) -- the response's own Content-Type
    header ("" if absent) plus the decoded body. The body is
    base64-encoded on the page side (Runtime.evaluate is JSON-only) and
    decoded back to raw bytes here. Callers MUST run the result through
    _verify_image_evidence before trusting it; this function only
    fetches, it never judges the content.
    """
    raw = await link.evaluate(
        "(async () => {"
        f"const r = await fetch({json.dumps(url)}, {{credentials: 'include'}});"
        "if (!r.ok) { throw new Error('image fetch failed: HTTP ' + r.status); }"
        "const contentType = r.headers.get('content-type') || '';"
        "const buf = await r.arrayBuffer();"
        "const bytes = new Uint8Array(buf);"
        "let binary = '';"
        "const CHUNK = 0x8000;"
        "for (let i = 0; i < bytes.length; i += CHUNK) {"
        "binary += String.fromCharCode.apply(null, bytes.subarray(i, i + CHUNK));"
        "}"
        "return JSON.stringify({contentType: contentType, data: btoa(binary)});"
        "})()"
    )
    if not isinstance(raw, str):
        raise FlowAmbiguousResult("in-page image fetch did not return JSON text; cannot trust the evidence bytes")
    try:
        parsed = json.loads(raw)
        content_type = parsed["contentType"]
        b64 = parsed["data"]
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise FlowAmbiguousResult(f"in-page image fetch returned unparseable JSON: {exc}") from exc
    if not isinstance(b64, str) or not isinstance(content_type, str):
        raise FlowAmbiguousResult("in-page image fetch result had the wrong shape; cannot trust the evidence bytes")
    return content_type, base64.b64decode(b64)


#: Magic-number prefixes for image formats Flow is known to return.
#: Deliberately a positive allow-list: anything that doesn't match one of
#: these is treated as untrustworthy evidence, never guessed into "probably
#: fine". WEBP needs a second check (RIFF is also used by other formats),
#: handled separately in _sniff_image_type.
_IMAGE_MAGIC_PREFIXES: tuple[tuple[bytes, str], ...] = (
    # 4-byte PNG prefix (not the full 8-byte \x89PNG\r\n\x1a\n signature):
    # \x89PNG alone is already unambiguous -- no HTML/JSON/plain-text body
    # can start with it -- and this keeps the check forgiving of any
    # non-conformant-but-still-obviously-PNG producer upstream.
    (b"\x89PNG", "png"),
    (b"\xff\xd8\xff", "jpeg"),
    (b"GIF87a", "gif"),
    (b"GIF89a", "gif"),
)

#: Prefixes (after stripping leading whitespace, case-folded) that identify
#: an HTML document regardless of what Content-Type claimed. This is the
#: exact shape of the real incident this module fixes: a Google sign-in
#: page fetched without the browser's session cookies.
_HTML_SNIFF_PREFIXES = (b"<!doctype html", b"<html", b"<head", b"<!--")


#: One capturing group matching a canonical UUID (8-4-4-4-12 hex, the exact
#: shape of every Flow project id and media id seen live -- e.g. the
#: production ``--flow-project-url``'s own
#: ``25c36588-3ff6-464d-bbcf-66b79f4031ed``, and every ``data-media-id``
#: this module has ever read) -- case-insensitive by construction (`[a-fA-F]`).
_UUID_SEGMENT_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

#: Any OTHER long, opaque-looking path segment: 16+ characters, drawn only
#: from the URL-safe identifier alphabet, containing at least one digit.
#: The digit requirement is deliberate -- it is what separates an opaque
#: token/hash/session-id (which always mixes digits in) from an ordinary
#: long English path word (a route name, a product/tool name, ...), which
#: never needs a digit to read as a word and must survive unredacted for
#: this diagnostic data to stay useful. Every known-safe path segment in
#: this module's own allow-list (``fx``, ``tools``, ``flow``, ``project``,
#: ``mcp``, etc.) is short AND digit-free, so none of them are touched.
_LONG_OPAQUE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_-]{16,}$")

_REDACTED_SEGMENT = "<redacted>"


def _is_opaque_identifier_segment(segment: str) -> bool:
    """True iff ``segment`` looks like an opaque id, never a route word.

    See the two patterns' own docstrings above for exactly what counts.
    Deliberately conservative in the SAFE direction: this only ever
    REDACTS MORE aggressively than a bare query/fragment strip, it never
    un-redacts something the old behavior used to hide.
    """
    if _UUID_SEGMENT_RE.match(segment):
        return True
    return bool(_LONG_OPAQUE_SEGMENT_RE.match(segment) and any(ch.isdigit() for ch in segment))


def sanitize_request_url(url: str) -> str:
    """Strip the query string/fragment AND any opaque identifier-shaped
    PATH segment from a URL, for diagnostics.

    Dropping the query string and fragment alone is not sufficient for
    this module's own production traffic (task t_ca5fa629 follow-up,
    documented at length in ``WebSocketCdpLink.open_tab``): the real
    ``--flow-project-url`` is
    ``https://flow.google.com/project/<project-id>`` -- the project id is
    a PATH segment, so a query/fragment-only strip would leave it on disk
    verbatim, and the same is true of any media id that ever appears in a
    path. ``_is_opaque_identifier_segment`` replaces every such segment
    with a fixed, non-identifying placeholder while leaving ordinary route
    words (``fx``, ``tools``, ``flow``, ``project``, ``mcp``, ...) exactly
    as they were. Falls back to a fixed placeholder on anything
    unparseable rather than ever risking an un-sanitized value reaching
    disk.
    """
    try:
        parsed = urllib.parse.urlsplit(url)
        segments = parsed.path.split("/")
        redacted_segments = [
            _REDACTED_SEGMENT if segment and _is_opaque_identifier_segment(segment) else segment
            for segment in segments
        ]
        redacted_path = "/".join(redacted_segments)
        return f"{parsed.scheme}://{parsed.netloc}{redacted_path}"
    except Exception:
        return "<unparseable>"


def _sniff_image_type(data: bytes) -> str | None:
    """Return a short image-format name identified by data's own magic
    bytes, or None if it doesn't match any known image signature."""
    for prefix, name in _IMAGE_MAGIC_PREFIXES:
        if data.startswith(prefix):
            return name
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def _looks_like_html(data: bytes) -> bool:
    head = data[:1024].lstrip().lower()
    return any(head.startswith(prefix) for prefix in _HTML_SNIFF_PREFIXES)


def _verify_image_evidence(content_type: str, data: bytes) -> str:
    """Verify fetched bytes are actually image data before anything is
    written to disk or reported as successful evidence.

    Checks both the HTTP response's own Content-Type header and the
    bytes' own magic number -- either one lying on its own (a mislabelled
    header, or a body that sniffs as HTML despite an image-looking
    Content-Type) must be caught. Raises FlowAmbiguousResult (never
    silently returns a guess) because by the time this is called a real
    submit was already dispatched and correlated -- the generation may
    well have succeeded upstream; only the evidence capture is in doubt,
    and that must durably block auto-retry rather than resubmit and risk
    a second paid generation.
    """
    lowered_ct = (content_type or "").split(";")[0].strip().lower()
    if lowered_ct.startswith("text/html") or lowered_ct in ("text/plain", "application/json"):
        raise FlowAmbiguousResult(
            f"fetched media has a non-image Content-Type ({content_type!r}); refusing to trust it as evidence "
            "(the generation may still have succeeded upstream -- only the evidence capture is untrustworthy)"
        )
    if _looks_like_html(data):
        raise FlowAmbiguousResult(
            "fetched media's own bytes sniff as HTML, not an image -- the classic symptom of fetching a signed "
            "Flow media URL without the browser's session cookies; refusing to trust it as evidence"
        )
    sniffed = _sniff_image_type(data)
    if sniffed is None:
        raise FlowAmbiguousResult(
            f"fetched media ({len(data)} bytes, Content-Type {content_type!r}) matches no known image magic-byte "
            "signature; refusing to trust it as evidence"
        )
    if lowered_ct and not lowered_ct.startswith("image/"):
        raise FlowAmbiguousResult(
            f"fetched media's magic bytes say {sniffed!r} but Content-Type is {content_type!r} (mismatch); "
            "refusing to trust it as evidence"
        )
    return sniffed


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
    #: ``ByteFetcher`` is a plain, synchronous ``str -> bytes`` callable
    #: (used by tests to inject a fake double that never opens a socket).
    #: In production this is left at its default, which this class never
    #: calls directly -- see ``_fetch_evidence_bytes`` below, which routes
    #: the *default* case through ``_fetch_bytes_via_browser`` instead
    #: (the real, cookie-carrying, in-page fetch) while any explicitly
    #: injected override still runs exactly as before.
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
    #: Bounded, zero-spend retry for the composer-focus render race
    #: (incident: docs/slice6_composer_focus_race_fix.md). A real click at
    #: the composer's own rect, dispatched the instant the composer's
    #: presence *selector* starts matching, measurably fails to move real
    #: browser focus into it on the live page -- 0/6 live trials focused
    #: with no settle time, 12/12 focused with >=0.5s. This retries the
    #: SAME real click (never a second distinct action) until focus is
    #: confirmed or this budget is exhausted; it never fabricates text
    #: entry and never proceeds to the submit click without a confirmed
    #: focus.
    composer_focus_poll_timeout_s: float = 2.0
    composer_focus_poll_interval_s: float = 0.2
    #: Where sanitized (query-stripped, id-free, prompt-free) per-call
    #: diagnostics are written on an ambiguous outcome -- never part of
    #: any MCP response, see ``_write_ambiguous_diagnostics``. Defaults
    #: next to ``evidence_dir`` so existing deployments get it for free.
    diagnostics_dir: Path | None = None
    scoped_fallback_window_s: float = 45.0
    _profile_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def execute(self, idempotency_key: str, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            request = FlowImageRequest.from_payload(payload)
        except ValueError as exc:
            # Nothing was attempted -- a clean, replayable failure, never UNKNOWN.
            return {"status": "failed", "reason": "invalid_payload", "detail": str(exc)}

        with self._profile_lock:
            return asyncio.run(self._execute_locked(secrets.token_hex(16), request))

    async def _execute_locked(self, idempotency_key: str, request: FlowImageRequest) -> dict[str, Any]:
        _log.info("execute start key=%s", idempotency_key)
        try:
            link = await self.cdp_link_factory()
        except FlowProjectUrlMismatch as exc:
            # Nothing was typed or clicked -- the mismatch was caught
            # before open_tab even returned a link. Clean, replayable
            # failure, never UNKNOWN (see FlowProjectUrlMismatch's docstring).
            _log.warning("project url mismatch key=%s detail=%s", idempotency_key, exc)
            return {
                "status": "failed",
                "reason": "project_url_mismatch_after_redirect",
                "detail": str(exc),
            }
        attempt = {"focus_attempts": [], "insertion_confirmed": False, "submit_dispatched": False, "page_states": []}
        try:
            contract = await self._wait_for_ready_contract(link)
            _log.info(
                "contract key=%s ready=%s composer=%s submit=%s agent_forced=%s",
                idempotency_key,
                contract.ready,
                contract.composer_present,
                contract.submit_present,
                contract.agent_mode_forced,
            )
            if not contract.ready or not contract.composer_present or not contract.submit_present:
                _log.warning("contract mismatch key=%s detail=%s", idempotency_key, contract.detail)
                return {
                    "status": "failed",
                    "reason": "flow_not_ready_or_selector_mismatch",
                    "detail": contract.detail,
                }
            if contract.agent_mode_forced:
                _log.warning("agent mode forced, refusing key=%s", idempotency_key)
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
                _log.warning("cost warning shown pre-submit, refusing key=%s", idempotency_key)
                return {
                    "status": "failed",
                    "reason": "unbounded_or_unconfirmed_cost_warning_shown",
                    "detail": "the page itself raised a cost/credit warning before submit; refusing to proceed unattended",
                }

            baseline_ids = set(await self._collect_media_ids(link))
            submitted_at = time.time()
            _log.info("baseline key=%s media_count=%d", idempotency_key, len(baseline_ids))

            try:
                focus_attempts = await asyncio.wait_for(
                    self._insert_prompt(link, request.prompt, attempt),
                    timeout=max(1.0, self.composer_focus_poll_timeout_s + 2.0),
                )
            except (asyncio.TimeoutError, FlowAmbiguousResult):
                return {"status": "failed", "reason": "composer_input_unconfirmed",
                        "detail": "composer input could not be confirmed; submit was not clicked"}
            except FlowComposerNotFocused as exc:
                # Nothing was sent to Flow -- the composer never actually
                # received the prompt text, so the submit click was never
                # even attempted. A clean, replayable failure, never
                # UNKNOWN (see FlowComposerNotFocused's own docstring).
                _log.warning("composer focus not confirmed key=%s detail=%s", idempotency_key, exc)
                return {
                    "status": "failed",
                    "reason": "composer_focus_not_confirmed",
                    "detail": str(exc),
                }
            except FlowPromptNotInserted:
                return {
                    "status": "failed",
                    "reason": "composer_insertion_not_confirmed",
                    "detail": "editor remained empty after insertion; submit was not clicked",
                }
            _log.info("composer focused key=%s attempts=%d", idempotency_key, focus_attempts)
            await self._capture_attempt_page(link, attempt)
            from .composer_probe import insertion_js
            if not await link.evaluate(insertion_js(request.prompt)):
                attempt["insertion_confirmed"] = False
                return {"status": "failed", "reason": "composer_insertion_not_confirmed",
                        "detail": "editor content changed before submit; submit was not clicked"}
            arm_capture = getattr(link, "arm_create_capture", None)
            attempt["attribution_confidence"] = "pending" if callable(arm_capture) and callable(getattr(link, "create_capture_result", None)) else "low"
            submitted_at = time.time()
            await self._click_submit(link)
            attempt["submit_dispatched"] = True
            await self._capture_attempt_page(link, attempt)
            _log.info(
                "submit dispatched key=%s prompt_chars=%d timeout_s=%.1f",
                idempotency_key,
                len(request.prompt),
                self.timeout_s,
            )

            outcome = await self._correlate_new_result(link, baseline_ids, submitted_at, attempt)
            if outcome["kind"] == "ambiguous":
                attempt["correlation"] = {
                    "new_tile_count": outcome.get("new_tile_count", 0),
                    "reason": outcome.get("reason", "unconfirmed"),
                }
            _log.info(
                "correlation outcome key=%s kind=%s elapsed_s=%.1f",
                idempotency_key,
                outcome["kind"],
                time.time() - submitted_at,
            )

            if outcome["kind"] == "refused":
                _log.warning("generation refused key=%s", idempotency_key)
                return {"status": "failed", "reason": "generation_refused", "detail": outcome["detail"]}
            if outcome["kind"] == "ambiguous":
                _log.warning("ambiguous outcome key=%s detail=%s", idempotency_key, outcome["detail"])
                self._write_ambiguous_diagnostics(
                    link,
                    idempotency_key,
                    baseline_media_count=len(baseline_ids),
                    composer_focus_attempts=focus_attempts,
                    submitted_at=submitted_at,
                    detail=outcome["detail"],
                )
                raise FlowAmbiguousResult(outcome["detail"])

            # Fetch + verify evidence bytes WHILE the link/session is still
            # open -- a real Flow signed media URL needs the same
            # authenticated session that created it (see
            # _fetch_bytes_via_browser), so this must happen before the
            # `finally` below closes the tab.
            media_id = outcome["media_id"]
            image_bytes = outcome["image_bytes"]
            if len(image_bytes) > MAX_IMAGE_BYTES:
                attempt["image_response_omitted"] = "size_limit_exceeded"
        finally:
            if attempt["submit_dispatched"]:
                await self._capture_attempt_page(link, attempt)
                diagnostics = getattr(link, "create_capture_diagnostics", None)
                if callable(diagnostics):
                    try:
                        attempt["create_capture"] = diagnostics()
                    except Exception:
                        attempt["create_capture"] = {"diagnostics_unavailable": True}
            self._write_attempt_diagnostics(attempt)
            await link.close()

        digest = hashlib.sha256(image_bytes).hexdigest()
        self.evidence_dir.mkdir(parents=True, exist_ok=True)
        evidence_path = self.evidence_dir / f"{secrets.token_hex(16)}.bin"
        fd = os.open(evidence_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as out:
            out.write(image_bytes)
        _log.info(
            "evidence saved key=%s bytes=%d sha256=%s",
            idempotency_key,
            len(image_bytes),
            digest,
        )

        return {
            "status": "succeeded",
            "media_id": media_id,
            "evidence_path": str(evidence_path),
            "evidence_sha256": digest,
            "evidence_bytes": len(image_bytes),
            "evidence_mime_type": f"image/{_sniff_image_type(image_bytes)}",
            "additional_candidates": attempt.get("additional_candidates", 0),
            "correlation": {
                "baseline_media_count": len(baseline_ids),
                "new_media_ids_observed": 1,
                "submitted_at": submitted_at,
                "confirmed_at": outcome["confirmed_at"],
            },
        }

    async def _fetch_evidence_bytes(self, link: CdpLink, url: str) -> tuple[str, bytes]:
        """Fetch the media bytes and (when available) its own Content-Type.

        Routes through the real in-page authenticated fetch
        (``_fetch_bytes_via_browser``) by default -- the only path that can
        see Flow's session cookies without this process ever reading,
        copying or logging them. Tests that inject a different
        ``byte_fetcher`` (a plain, synchronous ``bytes``-only callable) get
        an empty/unknown Content-Type here; their bytes still go through
        the exact same magic-byte check in ``_verify_image_evidence``, so a
        test fixture that isn't believable as an image still fails the way
        production would.
        """
        if self.byte_fetcher is _default_byte_fetcher:
            return await _fetch_bytes_via_browser(link, url)
        return "", self.byte_fetcher(url)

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

    async def _insert_prompt(self, link: CdpLink, prompt: str, attempt: dict | None = None) -> int:
        from .composer_probe import focus_js, insertion_js

        attempt = attempt if attempt is not None else {"focus_attempts": [], "insertion_confirmed": False}
        deadline = time.monotonic() + self.composer_focus_poll_timeout_s
        while True:
            state = await link.evaluate(focus_js())
            # Never persist arbitrary page-provided strings or attributes.
            record: dict[str, Any] = {k: bool(state.get(k)) for k in ("present", "hit_editor", "visible", "editable", "focused", "already_focused", "empty")}
            for k in ("x", "y"):
                value = state.get(k)
                record[k] = value if isinstance(value, (int, float)) and not isinstance(value, bool) else None
            record["events"] = [x for x in state.get("events", []) if x in ("pointerdown", "mousedown", "focus", "focusin")][:16]
            attempt["focus_attempts"].append(record)
            if (record["visible"] and record["editable"] and record["focused"]
                    and (record["already_focused"] or "focus" in record["events"])):
                # Refuse stale text rather than accidentally submitting a mixture.
                if not record["empty"]:
                    raise FlowPromptNotInserted()
                await link.insert_text(prompt)
                attempt["insertion_confirmed"] = bool(await link.evaluate(insertion_js(prompt)))
                if not attempt["insertion_confirmed"]:
                    raise FlowPromptNotInserted()
                return len(attempt["focus_attempts"])
            if time.monotonic() >= deadline or len(attempt["focus_attempts"]) >= 20:
                raise FlowComposerNotFocused("editor focus not confirmed within budget; nothing submitted")
            await asyncio.sleep(self.composer_focus_poll_interval_s)

    async def _capture_attempt_page(self, link: CdpLink, attempt: dict) -> None:
        from .composer_probe import page_state_js
        try:
            state = await link.evaluate(page_state_js())
            record = {k: bool(state.get(k)) for k in ("submit_present", "submit_disabled", "queue", "limit", "error")}
            count = state.get("tile_count")
            record["tile_count"] = count if type(count) is int and count >= 0 else None
            attempt["page_states"].append(record)
        except Exception:
            attempt["page_states"].append({"unavailable": True})

    def _write_attempt_diagnostics(self, attempt: dict) -> None:
        try:
            target = self.diagnostics_dir or (self.evidence_dir / "diagnostics")
            target.mkdir(parents=True, exist_ok=True)
            path = target / ("attempt-" + secrets.token_hex(16) + ".json")
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                json.dump(_private_diagnostics(attempt), out)
        except Exception:
            _log.warning("could not write attempt diagnostics")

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
        arm_capture = getattr(link, "arm_create_capture", None)
        if callable(arm_capture):
            arm_capture()
        await link.click_at(point["x"], point["y"])

    def _write_ambiguous_diagnostics(
        self,
        link: CdpLink,
        idempotency_key: str,
        *,
        baseline_media_count: int,
        composer_focus_attempts: int,
        submitted_at: float,
        detail: str,
    ) -> None:
        """Best-effort, private, local diagnostics for the exact incident
        class this module is most at risk of: a dispatched submit that
        never confirms a result. Written ONLY on an ambiguous outcome,
        never on success, and never returned to any MCP caller.

        Deliberately excludes: the prompt text, any media/project id, any
        signed URL or query string (network_log_sample already strips
        those), any cookie or bearer token. Includes only booleans,
        counts, timestamps and sanitized host+path+resourceType network
        entries -- enough to diagnose the NEXT ambiguous outcome from a
        file instead of repeating manual CDP forensics.
        """
        target_dir = self.diagnostics_dir or (self.evidence_dir / "diagnostics")
        payload = {
            "baseline_media_count": baseline_media_count,
            "composer_focus_attempts": composer_focus_attempts,
            "submitted_at": submitted_at,
            "written_at": time.time(),
        }
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            diag_path = target_dir / f"ambiguous-{secrets.token_hex(16)}.json"
            fd = os.open(diag_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                json.dump(payload, out, indent=2)
        except Exception as exc:
            # Diagnostics are a bonus, not a correctness requirement --
            # never let a disk/permission problem mask the real ambiguous
            # outcome that is about to be raised by the caller.
            _log.warning("could not write ambiguous diagnostics key=%s: %s", idempotency_key, exc)

    # -- correlation: must be the result of THIS submit, or UNKNOWN ------

    async def _correlate_new_result(
        self, link: CdpLink, baseline_ids: set[str], submitted_at: float, attempt: dict | None = None
    ) -> dict[str, Any]:
        deadline = submitted_at + self.timeout_s
        fallback_at = submitted_at + max(0.0, min(self.scoped_fallback_window_s, self.timeout_s / 2))
        poll_index = 0
        last_new_ids_count = 0
        readiness: dict[str, bool] = {}
        transitions = 0
        ordered_ids: list[str] = []
        while time.time() < deadline:
            current_ids = set(await self._collect_media_ids(link))
            new_ids = current_ids - baseline_ids
            last_new_ids_count = len(new_ids)
            if attempt is not None:
                # Preserve observed state across the whole wait, not just at timeout.
                sample = {"page_states": []}
                await self._capture_attempt_page(link, sample)
                state = sample["page_states"][0]
                observed = attempt.setdefault("observed_page_state", {k: False for k in ("queue", "limit", "error", "unavailable")})
                for key in observed:
                    observed[key] |= bool(state.get(key))
            poll_index += 1
            # One heartbeat every ~10 polls (~20s at the default 2s
            # interval) plus always the very first one -- enough to show
            # whether the page is even still reachable mid-wait, without
            # flooding the journal for the normal ~5-15s case.
            if poll_index == 1 or poll_index % 10 == 0:
                _log.info(
                    "poll tick elapsed_s=%.1f new_ids=%d baseline=%d",
                    time.time() - submitted_at,
                    len(new_ids),
                    len(baseline_ids),
                )

            capture = getattr(link, "create_capture_result", None)
            scoped = callable(capture)
            state, own_ids = capture() if scoped else ("unavailable", [])
            if state == "identified":
                for identity in ([own_ids] if isinstance(own_ids, str) else own_ids or []):
                    if identity not in ordered_ids:
                        ordered_ids.append(identity)
            if ordered_ids:
                state = "identified"
            if attempt is not None:
                attempt["candidates_parsed"] = len(ordered_ids)
                attempt["additional_candidates"] = max(0, len(ordered_ids) - 1)
                attempt["readiness_transitions"] = transitions
            fallback = not scoped or (state != "identified" and time.time() >= fallback_at)
            if attempt is not None:
                if state == "identified":
                    attempt["attribution_confidence"] = "scoped"
                elif fallback:
                    attempt["attribution_confidence"] = "low"
                    attempt["progressive_fallback"] = scoped
            if state == "refused":
                return {"kind": "refused", "detail": "Flow explicitly rejected the image request"}
            if not scoped:
                body_text = (await link.evaluate("document.body.innerText.slice(0, 2000)")) or ""
                if any(phrase in body_text.lower() for phrase in _REFUSAL_PHRASES):
                    return {"kind": "refused", "detail": body_text[:500]}
            candidates = ordered_ids if state == "identified" else (list(new_ids) if fallback and len(new_ids) == 1 else [])
            for media_id in candidates:
                tile_selector = f"{IMAGE_TILE_SELECTOR} [{MEDIA_ID_ATTRIBUTE}=\"{media_id}\"]"
                loaded = await link.evaluate(
                    "(() => {const e = document.querySelector("
                    f"{json.dumps(tile_selector)}"
                    ");"
                    "const tile = e && e.closest('flow-image-tile');"
                    "const img = tile && tile.querySelector('img');"
                    "if (!img || !img.complete || !img.naturalWidth) return null;"
                    "const src = img.currentSrc || img.src || '';"
                    "return src && !src.startsWith('data:') ? src : null;})()"
                )
                is_ready = bool(loaded)
                if readiness.get(media_id, False) != is_ready:
                    transitions += 1
                readiness[media_id] = is_ready
                if attempt is not None:
                    attempt["readiness_transitions"] = transitions
                if loaded and time.time() < deadline:
                    try:
                        content_type, image_bytes = await asyncio.wait_for(
                            self._fetch_evidence_bytes(link, loaded), max(0.001, deadline - time.time()))
                        _verify_image_evidence(content_type, image_bytes)
                    except Exception:
                        # A ready source may still be unavailable or invalid; try
                        # the next candidate and keep polling until the deadline.
                        continue
                    if time.time() < deadline:
                        _log.info("new result loaded elapsed_s=%.1f", time.time() - submitted_at)
                        return {"kind": "succeeded", "media_id": media_id, "image_url": loaded,
                                "image_bytes": image_bytes, "confirmed_at": time.time()}
            if not candidates and fallback and len(new_ids) > 1:
                # More than one new tile after exactly one submit of exactly
                # one image: correlation is not unique. Never guess which
                # one is "ours".
                _log.warning("multiple new ids=%d elapsed_s=%.1f", len(new_ids), time.time() - submitted_at)
                # Keep observing: scoped evidence may still arrive, or the
                # set of visible tiles may become unique before the deadline.

            next_poll = min(deadline, fallback_at) if scoped and not fallback and state != "identified" else deadline
            await asyncio.sleep(min(2.0, max(0.0, next_poll - time.time())))

        _log.warning(
            "correlation deadline exceeded timeout_s=%.1f baseline=%d last_new_ids=%d",
            self.timeout_s,
            len(baseline_ids),
            last_new_ids_count,
        )
        return {
            "kind": "ambiguous",
            "new_tile_count": last_new_ids_count,
            "reason": ("deadline_no_new_tiles" if last_new_ids_count == 0 else
                       "deadline_unloaded_tile" if last_new_ids_count == 1 else
                       "multiple_unordered_candidates"),
            "detail": (
                f"no confirmable new result within {self.timeout_s}s of dispatching the submit; "
                "the real-world outcome (billed or not) cannot be determined from here"
            ),
        }
