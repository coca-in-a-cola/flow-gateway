# Slice 6 driver — composer-focus render race (the real third-UNKNOWN cause)

## Incident

Deployed `d2eb1bc3` (the slice5 click-target-drift fix) reached dispatch under
the real `flow-gateway-python.service` (systemd) once: `contract ready=True`,
`baseline media_count=2`, `submit dispatched`, then the full 240s of poll
ticks reporting `new_ids=0`, and finally `FlowAmbiguousResult` with
`baseline=2 last_new_ids=0` -- byte-for-byte the same observable symptom as
the two PRIOR incidents (slice5), even though slice5's own fix (walking past
a `pointer-events: none` wrapper to the real clickable ancestor) was
confirmed correct and unregressed by its own real-Chromium test. This
produced a durable UNKNOWN idempotency row (a third one, per the owner's
explicit "do NOT retry those operations" instruction) and was NOT retried
blind.

## Investigation (read-only, zero-spend, correlated live CDP evidence)

Per the owner's brief: fresh read-only CDP probes against the real
authenticated production page (zero `Input.insertText`, zero submit clicks,
nothing billed), correlated DOM state with the driver's own code paths.

1. Confirmed `flow-gateway-python.service` (`d2eb1bc3`) and the real
   Chrome/CDP session (`sw-chrome@default.service`, port 9319) were both
   genuinely active on `webdock-agy` at the time of the failure
   (`systemctl status`, `journalctl`).
2. Re-ran the slice5 fix's own click-target-resolution logic
   (`_icon_button_js`) against the live submit button: it resolves to, and
   a real `document.elementFromPoint` hit-test at that point lands exactly
   on, `<flow-generate-icon-button>` -- the slice5 fix itself is NOT the
   problem; it is working exactly as designed.
3. Read the submit button's own state at that moment: the inner native
   `<button>` carries `disabled: true` and the `mat-mdc-button-disabled`
   class -- i.e. the *real* Angular Material control (not the click-target
   wrapper) is disabled. Material disables this control precisely when the
   composer has no text. This pointed at the composer, not the submit
   button, as the next thing to check.
4. Replayed the exact sequence `flow_driver.py`'s own `_insert_prompt`
   performs (click the composer's own rect, then `Input.insertText`) on a
   disposable new tab, immediately after the composer's PRESENCE selector
   (`flow-creative-agent-prompt-box [contenteditable='true']`) started
   matching -- the same timing production uses. Result across **6/6 fresh
   trials**: the click never moved `document.activeElement` away from
   `BODY`; `Input.insertText` therefore went nowhere; the composer's own
   `textLen` stayed `0`.
5. Re-ran the identical sequence with a deliberate settle delay between
   "composer selector matches" and the click: **0/6 focused with 0ms delay,
   12/12 focused with >=500ms delay** (two independent batches of 4 and 8
   trials, each a fresh tab, fresh navigation). A capturing
   `pointerdown`/`mousedown`/`focus`/`focusin` listener installed on one
   trial confirmed the real event sequence a successful click produces
   (`pointerdown` -> `mousedown` -> `focus`(`DIV.ProseMirror`) ->
   `focusin`) -- the mechanism is a genuine browser-internal rich-text
   editor (ProseMirror) hydration race: the custom element's presence
   selector matches before the editor's own focus/selection handling is
   fully wired up, for roughly half a second.
6. No sign-in prompt, no cost/credit warning, no `mat-dialog`/`cdk-overlay`
   modal, and no refusal phrase were present at any point -- this is not an
   authentication, quota, or policy problem.

## Root cause

`_insert_prompt` clicked the composer's own bounding-rect center and
immediately called `Input.insertText`, with no confirmation that the click
had actually moved browser focus into the composer. On the live page, the
composer's own custom element starts matching its presence selector
*before* its underlying rich-text editor (ProseMirror) has finished wiring
up real focus/selection handling -- for up to ~0.5s. A click dispatched
inside that window lands on a real, visible, `pointer-events: auto` element
(so the slice5 click-target-drift fix sees nothing wrong) but produces no
focus change, so the subsequently inserted text is silently dropped by the
page. With no prompt text in the composer, Flow's own Material button is
correctly `disabled`; the dispatched submit click on it is therefore a
real, successfully-delivered click that intentionally does nothing. This
explains the exact "contract ready, submit dispatched, zero new media for
the full timeout" symptom across all THREE incidents (two before the
slice5 fix, one after it) -- the slice5 fix addressed a real, independently
confirmed defect, but it was not the (only) cause of the "no new media"
symptom.

## Fix

`_insert_prompt` now retries the SAME real click (never a second, distinct
action; never a different coordinate) at the composer's rect, polling
(bounded, `composer_focus_poll_timeout_s=2.0s`, read-only between retries)
until a real-focus check (`document.activeElement.closest(COMPOSER_TAG)`)
confirms focus actually landed inside the composer, before calling
`Input.insertText` at all. If focus is never confirmed within the budget,
`_insert_prompt` raises a new `FlowComposerNotFocused` -- caught by
`_execute_locked` and returned as a clean, replayable
`{"status": "failed", "reason": "composer_focus_not_confirmed"}`, never a
`FlowAmbiguousResult`/durable UNKNOWN, because nothing was ever sent to
Flow in that case (no text, no submit click). This turns the exact failure
mode observed three times into either a self-healing retry (the common
case, live-measured at needing well under the 2s budget) or an honest,
diagnosable, non-billing-ambiguous failure.

## Diagnostics (owner's instrumentation ask)

`WebSocketCdpLink` now also enables `Network.enable` on every opened tab and
keeps a bounded, sanitized (query-string- and fragment-stripped) ring of
observed request method/host+path/resourceType triples --
`network_log_sample()`. On an ambiguous outcome only (never on success),
`FlowBrowserBackend._write_ambiguous_diagnostics` writes a private, `0600`
JSON file under `<evidence_dir>/diagnostics/<idempotency_key>.json`
containing: the baseline media count, the number of composer-focus click
attempts, submit/observation timestamps, the ambiguity detail string, and
the sanitized network sample. It never contains the prompt, any media or
project id, any signed URL/query string, or any cookie/bearer token. This
directly answers the owner's "preserve useful failed-tab diagnostic
metadata privately" instruction and turns the *next* ambiguous outcome
into something diagnosable from a file instead of repeating this task's
manual CDP forensics.

## Tests

`tests/test_flow_driver_composer_focus_race.py` (new): a `FakeCdpLink`
double (same established pattern this suite already uses for the analogous
contract-readiness race) proves (1) a focus confirmed only after N retries
still succeeds normally, clicking the composer the same number of times and
the submit button exactly once; (2) a focus that is never confirmed within
budget is a clean `"failed"` result with reason
`composer_focus_not_confirmed`, zero `Input.insertText` calls, and never a
raised exception out of `execute()`; (3) the raised
`FlowComposerNotFocused` type itself; (4) an ambiguous outcome writes the
sanitized `0600` diagnostics file described above, with the prompt text and
any query string absent from it. All 87 tests in the suite (82
pre-existing/slice5 + this file's 5) pass unchanged.

No change to `billing.py` or `idempotency.py`. The three existing durable
UNKNOWN/relevant ledger rows for the real failed calls are left exactly as
recorded, per the owner's explicit instruction not to reset the ledger.
