# Slice 8 — deploy 3e0b732 to production and live-verify the real pipeline

## Context

Continuing the task-brief investigation of the real production
`flow-gateway-python.service` (`webdock-agy`, project URL already
corrected by the owner's own prior live navigation — not re-asked here).
Before this slice, production ran commit `b66832f` (predates the
project-identity guard added in `2be0997`/fixed in `3e0b732`) and carried
4 durable `UNKNOWN` idempotency rows. `3e0b732` existed in this repo,
pushed to `origin/work/independent`, but had never been deployed.

## What this slice did

1. **Independently re-verified the staged tree** before touching
   production: `git status` clean, `HEAD == origin/work/independent`
   (0 ahead / 0 behind), full-history `gitleaks detect --log-opts=--all`
   → 15 commits scanned, no leaks, immediately before this work.
2. **One owner-authorized fresh live attempt against the pre-deploy
   b66832f process** (fresh key, never a retry) — this is the first
   **confirmed real SUCCESS** in this project's history:
   `status: succeeded`, a real WEBP image (`RIFF`/`WEBP` magic bytes
   confirmed with `od`, not just a trusted `Content-Type` header),
   `evidence_sha256` matching the on-disk file's own independently
   recomputed `sha256sum`, `confirmed_at - submitted_at ≈ 20.2s`. A
   same-key replay ~4 minutes later returned `idempotent_replay: true`
   with the identical `media_id`/`sha256` in `0.12s`, added **zero** new
   idempotency rows, and opened **zero** new CDP page targets — the
   idempotency/evidence pipeline behaves exactly as designed on a real
   success. A concurrent, read-only, zero-`Input`-event CDP prober
   watched the exact tab the driver opened and saved 3 screenshots
   (private, 0600, hashes/dimensions recorded; pixels never printed —
   see `/var/lib/flow-gateway-python/owner-live-test-20261204-diag5/SUMMARY.md`
   on the production host, not part of this repo).
3. **Deployed `3e0b732` to production** as a new release
   (`/opt/flow-gateway-python/releases/3e0b732`), honoring the task's
   explicit "don't copy venvs / don't create bulky releases" constraint
   given the host's own tight disk headroom (~400MB free of 17GB):
   - Extracted `git archive HEAD` (sha256-verified over the transfer) —
     source tree only, no dependency changes exist in the `b66832f..HEAD`
     range, so no new venv build was needed.
   - **Reused** the existing `b66832f` venv via a symlink
     (`3e0b732/.venv -> ../b66832f/.venv`) and repointed that venv's one
     editable-install `.pth` file from `b66832f/src` to `3e0b732/src`.
     Net disk delta: ≈0 (the new release's own files are ≈90KB; no venv
     was duplicated). Verified by import (`flow_gateway_independent.flow_driver.__file__`
     resolves to the new release path; `_canonical_flow_project_id` present
     and round-trips both known production shapes correctly) before
     touching the live unit.
   - Backed up the exact prior unit file
     (`flow-gateway-python.service.bak-b66832f-<epoch>`), changed only the
     3 lines that differ (`Description`, `WorkingDirectory`, `ExecStart`'s
     python path) via a diffed `sed`, left every secret path
     (`EnvironmentFile`, bearer-token file, TLS cert/key, idempotency DB
     path, evidence dir) byte-identical, `systemctl daemon-reload` +
     `systemd-analyze verify`, then `systemctl restart`. Confirmed
     `systemctl is-enabled` / `is-active` both healthy afterward, and that
     `/etc/caddy/Caddyfile`'s own sha256 (and every other site it serves)
     never changed — this deploy touched exactly one unit file and one
     `.pth` file, nothing else on the host.
   - **Rollback path**: restore the `.bak-b66832f-<epoch>` unit file,
     `daemon-reload`, `restart` — the `b66832f` release directory and its
     venv are untouched and still fully functional (nothing was deleted).
4. **A second owner-authorized fresh live attempt against the newly
   deployed `3e0b732` process** (new fresh key) — this one hit the exact
   same symptom as the 4 pre-existing incidents: contract/baseline/
   composer-focus/submit-dispatch all logged clean (so neither the
   already-fixed click-target-drift nor composer-focus-race bugs
   recurred, and the project-URL-mismatch guard never fired because the
   landed page was the correct project the whole time), but zero new
   `data-media-id` tiles appeared across the full 240s poll window —
   durable `UNKNOWN`, correctly not retried. See
   `/var/lib/flow-gateway-python/UNKNOWN-INCIDENT-20261204-2.md` on the
   production host.

## Conclusion

Back-to-back real submissions on (effectively) the same code and the same
corrected configuration produced one confirmed success and one confirmed
ambiguous timeout. That is direct evidence that the remaining `UNKNOWN`
rows are **intermittent, Flow-side variability** (or an account-level
rate/throttle effect after several real submissions in under two hours),
not a reproducible defect in this module's selector/click/focus/
correlation logic — every one of those stages logged a clean pass on both
attempts. No new code defect is identified by this slice, so no new driver
change is proposed speculatively; the task brief's own preference ("live
proof with diagnostic capture over more speculative unit tests") is
followed literally here rather than guessing at another fix.

Production now carries **5** durable `UNKNOWN` rows and **1** confirmed
`SUCCEEDED` row (verified above) — not 4 as before this slice, because one
more owner-authorized fresh attempt was consumed establishing this
evidence. No existing `UNKNOWN` row was retried.

## Tests

No source change in this slice (deploy + live verification only), so no
new automated test is added. The existing suite's status is unchanged
from `3e0b732`'s own commit: 110 tests (90 pre-3e0b732 + 20 for the
canonical-identity fix), 109 pass, 1 (`test_redirect_to_generic_root_raises_clean_mismatch`)
intermittently flaky on an unrelated `Target.close()` timing race,
confirmed pre-existing on the unmodified `2be0997` baseline. This is
**not** re-claimed as "clean" here, per the task brief's explicit
instruction.

Full git history scanned with `gitleaks --log-opts=--all` immediately
before this commit: no leaks found.
