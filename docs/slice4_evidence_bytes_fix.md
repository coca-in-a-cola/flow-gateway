# Slice 4 driver — evidence-bytes fix (MIME + magic-byte verification)

## Incident

The one owner-authorized live test generation (per task authorization)
dispatched a real submit against `flow.google.com` and `FlowBrowserBackend`
correctly, uniquely correlated exactly one new media tile (baseline 0 ->
1 new id, no ambiguity). The run was therefore reported `"status":
"succeeded"` in the idempotency ledger, and that status is accurate.

However, the *evidence bytes* saved alongside that success were wrong: the
file at `secrets/evidence/` for that run is an HTML document (confirmed via
`file`), not an image. The idempotency ledger's historical row for that key
is left exactly as originally recorded — see
`secrets/RECONCILIATION.json` (git-ignored, operator-only) for the full
reconciliation writeup and how the real image was separately recovered
read-only, without a second submit.

## Root cause

`flow_driver.py`'s default byte-fetcher (`_default_byte_fetcher`) used a
bare `urllib.request` call with no browser session. A real Flow signed
media URL is only servable to the *same authenticated browser session*
that created it; a cookie-less fetch returns HTTP 200 with a Google
sign-in HTML page instead of the image — no exception, no non-2xx status,
nothing that the pre-fix code would have noticed. The fetched bytes were
hashed and written to disk, and the backend reported "succeeded" with that
HTML masquerading as the evidence.

## Fix

1. `_fetch_bytes_via_browser` now performs the fetch *inside the page*
   over `Runtime.evaluate` with `fetch(url, {credentials: 'include'})`,
   reusing the page's own session/cookies automatically. This process
   never reads, copies or logs a cookie. It also now returns the
   response's own `Content-Type` header alongside the decoded bytes.
2. `_verify_image_evidence` checks BOTH the Content-Type header and the
   bytes' own magic number before anything is trusted, written to disk,
   or reported as a success — catching either one lying on its own (a
   mislabelled header, or a body that sniffs as HTML despite an
   image-looking Content-Type).
3. `FlowBrowserBackend._execute_locked` now fetches + verifies evidence
   **before** closing the CDP link/tab (previously the link was closed
   first, which is also why the cookie-less fallback was "needed" at
   all), and raises `FlowAmbiguousResult` — the module's existing
   durable-UNKNOWN path — when verification fails. This is deliberate:
   by the time evidence is being fetched, a real submit was already
   dispatched and uniquely correlated, so the generation may well have
   succeeded upstream; only the evidence capture is in doubt, and the
   honest, non-silently-guessing response is to block automatic retry
   rather than risk a second paid generation.

No change to `billing.py` or `idempotency.py` — the existing durable-UNKNOWN
semantics for backend exceptions already do the right thing here.

## Tests

`tests/test_flow_driver_evidence_verification.py` (new) covers the magic-
byte sniffer, the combined MIME+bytes verification gate (including the
"lying Content-Type" case), `_fetch_bytes_via_browser`'s Content-Type
threading, and two end-to-end `FlowBrowserBackend.execute` cases through
the *real* default byte-fetcher path (every pre-existing synthetic test
overrides `byte_fetcher` and never exercised this path): one reproducing
the HTML incident (must raise, must write nothing to the evidence dir),
one with a genuine image (must still succeed and save correctly, 0600).

Two pre-existing test fixtures used placeholder "evidence" bytes with no
real image signature (`test_flow_driver_synthetic.py`,
`test_flow_driver_mcp_integration.py`); both now use a minimal PNG magic
prefix so the new verification gate doesn't reject test doubles that were
never meant to represent real image content.
