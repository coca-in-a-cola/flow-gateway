# Slice 9 — harden network diagnostics so the NEXT ambiguous outcome is actually diagnosable (task t_ca5fa629 follow-up)

## The concrete, observed gap (not speculation)

Slice 8 deployed `3e0b732` and recorded a 6th durable-`UNKNOWN` row
(`deploy-verify-t-ca5fa629-...`), concluding "intermittent Flow-side
variability, not a reproduced driver defect." That conclusion was **not
actually checkable** from this module's own diagnostics: both real
ambiguous-outcome files on `webdock-agy`,

```
evidence/diagnostics/60f39b5b-a66c-4d84-bdab-23c3f9c82541.json
evidence/diagnostics/deploy-verify-t-ca5fa629-77883f0d-f1df-41c6-901e-d458a01e8529.json
```

both show `"network_sample": []`. That is not a coincidence — `b66832f`
deliberately held `Network.enable` OFF (see the "SAFETY HOLD" comment it
added in `WebSocketCdpLink.open_tab`) because the then-current
`sanitize_request_url()` only stripped the query string and fragment,
and this module's own production project URL,
`https://flow.google.com/project/<project-id>`, carries that id as a
PATH segment — which would have survived unredacted and landed on disk,
contradicting the module's own secret-free-diagnostics guarantee. The
hold's own comment named the exact condition for lifting it: "until
`sanitize_request_url()` is hardened to also redact opaque/
identifier-shaped path segments."

In other words: every durable `UNKNOWN` produced since `b66832f`
(4 of the 5 UNKNOWN rows currently on production) was, by construction,
undiagnosable from the one signal that could actually distinguish
"the submit request never reached Flow / got a non-2xx response" from
"the request succeeded upstream and only the UI correlation is slow" —
this follow-up's job is to close that specific, cited gap, not to invent
a new theory about Flow's own behavior.

## Fix

`flow_driver.py`:

- `sanitize_request_url()` now redacts any opaque, identifier-shaped PATH
  segment, not just the query string/fragment:
  - a canonical UUID shape (8-4-4-4-12 hex) — exactly what every known
    Flow project id and media id looks like, including the real
    configured production project id — is always redacted;
  - any other 16+ character segment drawn only from the URL-safe
    identifier alphabet (`[A-Za-z0-9_-]`) that contains at least one
    digit is also redacted (covers a bare hex/session/request id that
    isn't dash-grouped like a UUID).
  - Ordinary route words this module's own allow-list already uses
    (`fx`, `tools`, `flow`, `project`, `mcp`, ...) are short and
    digit-free, so they pass through untouched — the diagnostic data
    stays readable.
- `WebSocketCdpLink.open_tab` now sends `Network.enable` again (it was
  the only domain deliberately left off). With the above hardening in
  place, every `Network.requestWillBeSent` entry kept in
  `self._network_log` / returned by `network_log_sample()` /written by
  `_write_ambiguous_diagnostics()` is host+redacted-path+resourceType
  only — still never a query string, fragment, cookie, header or body.

No other behavior changes: the submit/click/focus/correlation logic that
produced the 6th UNKNOWN is completely untouched, because nothing here
reproduces a defect in it — the actual, confirmed gap is purely in what
evidence was being captured for the *next* one.

## Tests

- `tests/test_sanitize_request_url_opaque_segments.py` (new, 10 cases,
  pure unit tests): the real production project id and a real media id
  get redacted when embedded as a path segment; every allow-listed route
  word used by this module's own `_KNOWN_FLOW_PROJECT_URL_SHAPES` survives
  unredacted; a short version/date-shaped segment (`v1`, `2026`) is not
  mistaken for an opaque id; a long but digit-free English word is not
  redacted; a bare (non-UUID) long hex token is still redacted; the
  pre-existing query/fragment-strip guarantee is unchanged (non-
  regression); an unparseable URL still falls back to the fixed
  placeholder; a root/no-path URL is unaffected.
- `tests/test_flow_driver_network_log_enabled.py` (new, 1 case, real
  headless Chromium, same pattern as
  `test_flow_driver_project_url_redirect.py`): opens a real tab, triggers
  a real image request well *after* `open_tab` returns (so the
  did-`Network.enable`-even-apply-before-the-initial-navigation race
  that a naive "page load" test would hit cannot produce a false pass —
  confirmed by hand that relying on the fixture's own initial navigation
  request is unreliable for this reason, see the test's own docstring),
  and asserts `network_log_sample()` is non-empty and every entry is
  already query/fragment/injected-opaque-id-free. Skips cleanly when no
  chromium/google-chrome binary is on `PATH`.

Full suite: 120 tests (110 pre-existing + this slice's 10). All 120 pass
locally in the staged tree before touching production, including the one
previously-noted intermittently-flaky real-redirect test (passed clean
this run; still not re-claimed as permanently fixed, consistent with
slice 7b/8's own caveat).

Full git history scanned with `gitleaks --log-opts=--all` immediately
before this commit: no leaks found (see commit log for the exact finding
count).

## What this slice deliberately does NOT do

- It does not resubmit, retry, or touch any of the 5 existing durable
  `UNKNOWN` idempotency rows — none of them are replayed, per the
  owner's standing instruction and `IdempotencyUnknownOutcomeError`'s own
  contract.
- It does not claim the 6th UNKNOWN is now "explained" — it only removes
  the specific, concrete obstacle (an always-empty `network_sample`) that
  made slice 8's "intermittent Flow-side variability" conclusion
  unverifiable from this module's own evidence. The NEXT ambiguous
  outcome (if any) will have a populated, sanitized `network_sample` to
  actually check that theory against, instead of requiring fresh manual
  CDP forensics.
- It does not change `timeout_s`, the poll interval, the selector
  contract, or any retry/backoff behavior.
