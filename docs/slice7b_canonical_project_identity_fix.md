# Slice 7b — fix the slice7 guard's own false-reject regression

## Regression

`2be0997` ("flow_driver: catch stale project-URL redirect behind the real
4th UNKNOWN") added `_verify_landed_path`, comparing the **raw path text**
of the configured `--flow-project-url` against `location.pathname` after
the document settles. That text compare has a demonstrable false-positive:
the actually configured production URL,
`https://labs.google/fx/tools/flow/project/<id>`, legitimately redirects to
`https://flow.google.com/project/<id>` — same project, same id, a
genuinely different host **and** a genuinely different path shape
(`/fx/tools/flow/project/<id>` vs `/project/<id>`). A text compare rejects
that legitimate redirect exactly the same way it (correctly) rejects the
real incident (landing on the generic, id-less `flow.google.com` root), so
every real submission under the real configured URL would have raised a
false `FlowProjectUrlMismatch` before ever reaching the composer.

## Fix

`_verify_landed_path` now compares **canonical project identity** against
an explicit, closed allow-list of known host+path shapes
(`_KNOWN_FLOW_PROJECT_URL_SHAPES` / `_canonical_flow_project_id` /
`_is_known_flow_production_host` in `flow_driver.py`):

- Exactly two recognized production shapes: `labs.google` + the
  `/fx/tools/flow/project/<id>` path, and `flow.google.com` + the
  `/project/<id>` path. Host comparison is always exact-string equality,
  never a prefix/suffix/substring check, so a deceptive host
  (`flow.google.com.evil.example`, `evil.flow.google.com`, etc.) can never
  pass.
- When the **configured** URL's host is one of those two, the landed page
  must also be an exact match for one of those same two shapes, and its
  extracted project id must equal the configured one. A different id, an
  unrecognized/deceptive landed host, or a landed path that doesn't exactly
  match its own host's required shape (extra/missing segments) all fail
  closed into the same clean `FlowProjectUrlMismatch` as before — nothing
  was typed or clicked on that page either way.
- When the configured host is outside that allow-list (e.g. this module's
  own `file://` test fixtures, or any non-production deployment), the
  original literal path-containment compare is preserved unchanged, so
  every pre-existing fixture's behavior is unaffected.
- Neither URL's full text nor the extracted project id is ever logged,
  printed, or placed in any exception message — only booleans and a fixed,
  generic message cross back into Python.

This is a guard-correctness fix only. It does not change, diagnose or
resolve the *cause* of the four prior durable `UNKNOWN` rows; those remain
exactly as they were, and the owner action already on record (confirm and
configure the correct Flow project URL) is unchanged and still required.

## Tests

`tests/test_flow_driver_canonical_project_identity.py` (new, 20 cases, pure
unit tests — no browser, no network): the legitimate labs→flow redirect
with a matching id is accepted; a direct (non-redirected) `flow.google.com`
URL still works; a wrong id after redirect fails closed; the original
generic-root incident shape still fails closed (non-regression); several
deceptive-host variants (suffix-spoof, subdomain-spoof, trailing
whitespace) all fail closed even when the path/id otherwise matches; an
ambiguous extra path segment on an otherwise-known host fails closed; a
bare-root configured URL still skips the check entirely; and a
non-production configured host still gets the original literal
path-containment behavior. None of the exception messages in these tests
ever contain the test's own fake project ids or hosts.

`tests/test_flow_driver_project_url_redirect.py` (pre-existing, real
headless Chromium, unmodified by this fix): all 3 cases still pass,
confirming the real-redirect-mechanics coverage is unaffected.

Full suite: 110 tests (90 pre-existing + this file's 20 new). 109 pass.
One pre-existing test,
`test_redirect_to_generic_root_raises_clean_mismatch`, is intermittently
flaky (a `Target.close()` timing race against Chrome's own `json/list`
reporting) — confirmed present, with the same ~1-in-3 failure rate, on the
unmodified `2be0997` baseline via `git stash` before this fix touched
anything, so it is pre-existing and unrelated to this change, not
something introduced here.

Full git history scanned with gitleaks (`--log-opts="--all"`) immediately
before this commit: no leaks found.
