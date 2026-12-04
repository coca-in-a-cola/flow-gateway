# Slice 5 driver — click-target drift fix (pointer-events:none wrapper)

## Incident

Deployed `c35d0247` reached dispatch twice under the real `flow-gateway-python.service`
(systemd, not the earlier localhost manual test): each call logged `contract ready=True`,
a non-empty baseline media count, `submit dispatched`, then twenty 20s poll ticks all
reporting `new_ids=0`, and finally `FlowAmbiguousResult` after the full configured
`240.0s` with `baseline=2 last_new_ids=0`. Both calls produced a durable UNKNOWN
idempotency row (per `prod-py-live*` keys); neither was retried (correct per
`billing.py`'s existing durable-UNKNOWN semantics) and neither was "fixed" by retrying
blind.

## Investigation (read-only, zero-spend, per the owner's bounded-investigation brief)

1. Confirmed `flow-gateway-python.service` (`c35d0247`) and the real Chrome/CDP session
   (`sw-chrome@default.service`, port 9319) were both genuinely active on `webdock-agy`
   at the time of the failures (`journalctl`, `ss -ltnp`, `ps`).
2. Opened a **fresh, read-only** CDP tab at the exact production project URL (same
   `WebSocketCdpLink.open_tab` call the driver itself makes) -- zero `Input.*` events,
   nothing typed, nothing clicked. The contract check passed (`ready=1 composer=1`,
   `submit_icon_exists=True`), matching the failing jobs' own "contract ready=True" log
   line -- so this is not a readiness/selector-presence regression.
3. The same read-only tab's `document.elementFromPoint()` at the matched submit
   `<button>`'s own `getBoundingClientRect()` center resolved to a **different**
   element, `<flow-generate-icon-button>` -- not the button itself, and not a
   descendant of it.
4. `window.getComputedStyle(button).pointerEvents` on that exact `<button>` is
   `"none"`. Per the CSS hit-testing spec, an element with `pointer-events: none` is
   skipped during hit-testing; a real click at its own coordinates is delivered to
   whatever is "beneath" it -- here, its own parent custom element, which is the one
   that actually owns the generate action (`aria-label="Начать генерацию"` i.e. "Start
   generation", confirmed on the live button).
5. A single atomic `Runtime.evaluate` call (to rule out any render-race between
   sub-measurements) confirmed, in one shot: the button's own rect, its
   `pointer-events: none`, `elementFromPoint` at that rect resolving to
   `FLOW-GENERATE-ICON-BUTTON`, the ancestor-walk result (`FLOW-GENERATE-ICON-BUTTON`,
   the first ancestor whose own `pointer-events` is not `none`), that ancestor's own
   (different, non-overlapping-enough) rect, and `elementFromPoint` at *that* rect
   correctly resolving back to the ancestor itself.

## Root cause

The live page wraps the semantic `arrow_forward` submit icon-button in a custom
element (`<flow-generate-icon-button>`) that owns the real click handling, and sets
the inner native `<button>`'s own CSS to `pointer-events: none` -- a vendor UI
revision that post-dates the original selector contract confirmed in
`docs/slice4_driver_plan.md`. `flow_driver.py`'s `_icon_button_js(mode="rect")`
computed the click point from that inner `<button>`'s own bounding rect; because the
button is `pointer-events: none`, Chrome's real hit-test at that exact coordinate
resolves to a *different* element than the one the coordinate was computed from, and
whether a real click there lands inside the actual (differently-sized/offset) host box
is accidental, not guaranteed. On the production page the two boxes' overlap was
apparently insufficient for the dispatched click to register as the host's own click
-- exactly matching "a submit was dispatched, and zero new media ever appeared,
for the full configured timeout, twice."

This is a selector/click-target **drift**, not a readiness, authentication, quota,
challenge, or mode-change problem: the read-only probes above found no sign-in
prompt, no cost/credit warning, no `mat-dialog`/`cdk-overlay` modal, no agent-mode
forcing, and no refusal phrase anywhere in the page body.

## Fix

`_icon_button_js` (used for both the submit button and the agent-panel close-icon
lookup) now walks up from the matched `<button>` -- bounded at 8 hops and at the
`scope` element itself -- to the first ancestor whose own computed `pointer-events`
is **not** `"none"`, and resolves/clicks/reports existence based on THAT element
instead of the inner button. For an ordinary, unwrapped button (every pre-existing
test fixture, and presumably most of the page) this resolves to the button itself on
the very first iteration -- no behavior change there. `mode="exists"` now means
"exists AND is reachable by a real click", which is the more correct definition for a
button used to decide whether the page is submit-ready in the first place.

## Tests

`tests/test_flow_driver_click_target_drift.py` (new) is the one test file in this
project that is deliberately *not* a `FakeCdpLink` double: it launches a real, local,
headless Chromium against a `file://` fixture (never `flow.google.com`, zero network,
zero spend) that reproduces the exact DOM shape confirmed live -- a `pointer-events:
none` button nested in a host whose own box does not fully overlap the button's box --
and exercises the real `_icon_button_js` output plus the real
`WebSocketCdpLink.click_at` dispatch against it. It proves, with a real browser's real
hit-testing: (1) the fix resolves to and successfully clicks the host, (2) the exact
pre-fix behavior (clicking the button's own rect) reproduces the incident byte-for-byte
-- the click lands on neither element -- and (3) an ordinary unwrapped button is
unaffected (non-regression). All 79 pre-existing tests still pass unchanged.

No change to `billing.py` or `idempotency.py`. The two existing durable-UNKNOWN
ledger rows for the real failed calls are left exactly as recorded, per the owner's
explicit instruction not to reset the ledger; they are an honest record of what those
specific calls actually observed.
