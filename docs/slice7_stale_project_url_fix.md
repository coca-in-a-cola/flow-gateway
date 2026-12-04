# Slice 7 driver — stale project-URL domain drift (the real 4th-UNKNOWN cause)

## Incident

The idempotency store accumulated a 4th durable `UNKNOWN` row, this one
dispatched under commit `b66832f` -- i.e. *after* both the slice5
click-target-drift fix and the slice6 composer-focus-race fix were already
live. Its private per-call diagnostics file (`docs/slice6_composer_focus_race_fix.md`'s
feature) recorded `composer_focus_attempts: 1` (the slice6 fix worked
correctly on the first try, no retry needed, no regression there) and the
same generic `"no confirmable new result within 240.0s ..."` detail the
prior three incidents also show -- i.e. a real submit was dispatched and
then nothing observable happened for the full timeout, same symptom shape,
genuinely different cause.

## Investigation (read-only, zero-spend, correlated live CDP evidence)

Per the owner's standing brief for this project: bounded, read-only CDP
probes against the real authenticated production session -- zero
`Input.insertText`, zero submit clicks, nothing billed.

1. Confirmed via `systemctl status` that commit `b66832f` was the active
   release and its own `ExecStart` carries
   `--flow-project-url https://labs.google/fx/tools/flow/project/<id>`
   (host/path/id never reproduced outside this one diagnostic step; the
   rest of this report and the code fix below compare paths only as
   in-process booleans).
2. Queried the production idempotency store (read-only, aggregate counts
   only): exactly 4 rows, all `status=UNKNOWN`, none other. Their
   `created_at`/`updated_at` line up one-to-one with releases
   `9b75cff0`, `c35d0247` (the two pre-slice5 incidents), `d2eb1bc3` (the
   slice6-documented 3rd incident), and `b66832f` (this one) -- confirming
   this is genuinely the first submit attempt to reach dispatch under the
   composer-focus-race fix, and it still produced a durable UNKNOWN.
3. Listed every open CDP page target on the real Chrome session
   (`sw-chrome@default.service`, port 9319): **zero** targets currently
   report a URL under the configured `labs.google/fx/tools/flow/project/`
   path; every page target resolves to the generic `flow.google.com` root
   instead -- the same root the module's own docstrings and
   `READY_SELECTOR` comment already describe as the real target
   (`"Real Flow (flow.google.com) image-generation driver"`,
   `".settings-trigger-button" # ... on flow.google.com`), and the exact
   domain the `b66832f` commit message itself already named as "this
   service's own production page" during its unrelated `Network.enable`
   review.
4. Two of those root-page targets report `composerPresent: true` and
   `mediaTileCount: 2` -- an exact match for the 4th incident's own
   recorded `baseline_media_count: 2`. This is strong corroborating
   evidence (not proof by itself, since these are leftover tabs from
   earlier investigation, not the incident's own now-closed tab) that the
   incident's tab, when it navigated to the configured `labs.google` URL,
   landed on this same generic root with this same selector contract.
5. Resource-Timing status-class aggregates (never host/path/query) on
   those same tabs show no abnormal status mix in the available window;
   nothing points at the already-fixed click-target or composer-focus
   causes recurring.

## Root cause

The composer-focus-race fix (slice6) and the click-target-drift fix
(slice5) both worked exactly as designed -- `composer_focus_attempts: 1`
proves the former, and no symptom matching the latter appeared. The
actual new defect: the configured `--flow-project-url` does not resolve to
the specific intended project at all. It lands on Flow's generic
application root, which still happens to expose a matching composer and
submit-button selector contract (so this module's zero-spend
`_wait_for_ready_contract` reports `ready`), so the driver proceeds to
focus the composer, insert the prompt, and click submit against a page
that was never bound to the owner's intended project -- then waits the
full timeout for a result that this generic context cannot produce the
way the driver expects to observe it. `WebSocketCdpLink._wait_for_load`
already accepted an `expected_url` parameter for exactly this purpose but,
by its own prior docstring, deliberately never compared it ("accepted for
a future, stricter check but is not currently compared").

## Fix

`_wait_for_load` now calls a new `_verify_landed_path` after the document
settles (`readyState === 'complete'`, not blank): it compares only the
*path* component of the configured `expected_url` against the tab's own
`location.pathname`, entirely in-process as a boolean -- neither URL is
ever logged, printed, or included in any diagnostic/exception message. A
bare-root configured URL (no meaningful path) skips the check, so every
existing test fixture and any genuinely path-less configuration is
unaffected. A mismatch raises the new `FlowProjectUrlMismatch` *before*
`open_tab` returns a link -- i.e. before the cost-warning check, the
baseline media read, `Input.insertText`, or the submit click are ever
reached -- and `open_tab` closes the mismatched tab itself so nothing
lingers in the profile. `_execute_locked` catches `FlowProjectUrlMismatch`
around the `cdp_link_factory()` call and returns a clean, replayable
`{"status": "failed", "reason": "project_url_mismatch_after_redirect"}`,
never a durable UNKNOWN, because nothing was ever typed or clicked on that
page.

This fix cannot, by itself, make the *existing* misconfigured
`--flow-project-url` resolve to the owner's actual intended project --
only the owner can supply the correct current project URL (this report
deliberately does not guess, fabricate, or print one). What it does
guarantee is that the *next* time this exact drift happens, it produces an
honest, zero-spend, immediately diagnosable failure instead of a 240s
dispatch-then-ambiguous UNKNOWN that burns another idempotency row.

**Owner action required, not performed here:** confirm the current,
correct Flow project URL and update the `flow-gateway-python.service`
unit's `--flow-project-url` flag to it. Per the task's explicit
instruction, no fresh live/paid submission was attempted in this task --
diagnosis is required before any further live test, and the one missing
piece (the actual correct project URL) is an owner decision, not something
this report infers or invents.

## Tests

`tests/test_flow_driver_project_url_redirect.py` (new, real-headless-Chromium,
same established pattern as `test_flow_driver_click_target_drift.py` --
zero mocks below the CDP transport layer, `file://` fixtures only, never
`flow.google.com`):

1. A configured-URL fixture that client-side-redirects to a different
   local path (standing in for the generic root) makes `open_tab` raise
   `FlowProjectUrlMismatch`, and leaves no matching CDP target open
   afterward.
2. Non-regression: a page that loads directly at the configured path
   (no redirect -- every pre-existing fixture's shape) still opens
   cleanly.
3. A bare-root configured URL (no meaningful path) skips the check even
   when the loaded document's own path differs.

All 90 tests in the suite (87 pre-existing + this file's 3) pass.

No change to `billing.py` or `idempotency.py`. All four existing durable
UNKNOWN/relevant ledger rows are left exactly as recorded, per the
owner's explicit instruction not to reset the ledger.
