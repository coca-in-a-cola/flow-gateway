# Slice 4 driver — recon findings and implementation plan

Status: **planning/recon only. No browser was started, no generation was submitted,
no production service or config was changed by this pass.** This note records what
was verified live on the owner's `webdock-agy` host and proposes the concrete
interfaces for the real Flow driver behind `BillingGateway.submit()`
(`execute(idempotency_key, payload) -> dict`), per README "Next step".

Clean-room note: everything below comes from (a) `docs/behavioral_spec.txt` in this
repo, (b) read-only, non-secret probes of `webdock-agy` (process list, systemd unit
text, a public MIT-licensed third-party tool's own source/CLI, and a local DB/JSON
read filtered of any secret values), and (c) the general `browser-driving-tool-hosting`
skill. No code, fixtures, history or internal names were read from the old/upstream
flow-gateway project (`/opt/flow-gateway` on that host, and the old workspace at
`/home/tyler/workspaces/flow-gateway`) — both were deliberately left unopened.

## 1. What is live on `webdock-agy` right now

- **No Chrome/CDP session is currently running.** `sw-xvfb.service` and
  `sw-chrome@default.service` both exited cleanly (status 0) ~11h before this probe;
  no `chrome` process, no listener on the profile's derived debug port.
- **An old, separate, already-deployed Node service (`flow-gateway-diagnostic.service`,
  "Flow Gateway attach-only diagnostic MCP") is active**, but by design it only
  *attaches* to an existing CDP session on a fixed port — with no browser running it
  has nothing to attach to. This is the forbidden-to-read old project; only its
  process/unit metadata (name, args, port) was observed, never its code.
- **Host disk is at 95% (932 MB free on a 17 GB root volume).** A headful Chrome
  profile for this account is already 366 MB on disk; starting a new browser safely
  needs headroom freed first. `docker system df` shows ~550 MB of reclaimable
  build-cache/unused-image space as the lowest-risk way to free it — a decision for
  the owner, not taken in this pass.
- **A public, MIT-licensed, third-party browser-automation tool
  (`studiowright`, github.com/umutkocak/studiowright) is checked out as source at
  `/opt/studiowright-src` but is *not installed/runnable yet*** (no venv, no
  `studiowright` package on the interpreter, no `sw` on `PATH`). It is a different
  project from the old flow-gateway and is **not** the thing we were told not to read.
  Its CLI/library already implements exactly the shape Slice 4 needs:
  `sw auth login|list|logout`, `sw video`, `sw download`, `sw media list`,
  `sw doctor` (explicitly "spends nothing"), `sw credits`, `sw pace show|set`, and
  `sw mcp` (a ready-made stdio MCP server, `studiowright.mcp_server.run()`).

## 2. Account / authorization status

- A Chrome profile named `default` exists at the conventional StudioWright path
  (`.../studiowright/profiles/default`), owned by the host's `studio` service user,
  dedicated (not the host's default browser profile) — satisfies spec AC4's
  isolation requirement structurally.
- Reading that profile's own `Default/Preferences` JSON (the same file
  `studiowright`'s `sw auth list` reads) shows **exactly one `account_info` entry
  with a non-empty email and a non-empty Google account (gaia) id** — i.e. **an
  owner-accessible Google account is present and was successfully signed in on this
  profile.** No email, cookie or token value is reproduced here or anywhere in chat.
- This profile's local job history (StudioWright's own SQLite store) shows exactly
  one Flow project ever created and exactly **two prior generation attempts, both
  `image` jobs, both `failed`** on 2026-11-30, with the error
  `the Flow project did not become ready (...); is the profile signed in?` — this is
  the *exact* decoy-message pattern documented in `browser-driving-tool-hosting`
  §8: that message names "not signed in" by construction even when the real cause is
  a UI/selector-contract mismatch. Given the Preferences evidence above (a real,
  completed sign-in on this profile), **"account absent/never signed in" is the less
  likely explanation** — but it is not yet *proven* current, because Google sessions
  can expire independently of the local account_info record, and no live CDP read
  of the page was performed in this pass (see §4, Gate 1).
- Net: **account presence = yes (verified on disk). Current live sign-in state =
  not yet proven, pending one zero-cost CDP read** — this is the one concrete
  unknown this recon leaves, and it is answerable without any spend.
- No pacing/cooldown/refusal record exists for this profile (the pacing table is
  empty) — the two failures were readiness failures before any submit RPC, so
  nothing was ever billed and no "unusual activity" refusal was ever recorded.

## 3. How a result is obtained (confirmed from the public tool's own source, not upstream's)

`studiowright`'s Flow page driver (`flow/page.py`, MIT-licensed, public):

1. `ready()` waits for `READY = ".settings-trigger-button"` to be visible (after
   leaving "agent mode" and clearing cookie/dialog blockers) before any other
   selector is touched. This is the single gate that turns "page open" into "page
   usable", and it is the exact selector family this project's `browser-driving-tool-hosting`
   skill already names as the canary for a vendor UI rollout.
2. Submission types into `BOX = "flow-prompt-box"` → `COMPOSER = "flow-prompt-box
   [contenteditable='true']"` and clicks `SUBMIT`.
3. **The result is not read from the DOM grid** — it is read from Flow's own
   `batchexecute` RPC replies observed on the network (`ReplyWatch`), parsed for
   per-medium status (`queued` → `running` → `done`) keyed by `media_id`, and for a
   signed, time-limited media URL once done. If the mode doesn't push a URL
   proactively, the driver opens the medium's edit view once, which makes the page
   fetch (and the driver capture) a fresh signed URL.
4. A separate `download(url, target)` step then fetches the actual bytes to a local
   folder on the browser host — the "result" an MCP caller gets back is therefore
   (a) status/polling via the MCP tool and (b) a file path or signed URL, not a
   value baked into the submit response.
5. Failures surface either as a readiness exception (nothing submitted, nothing
   billed — matches the two prior incidents) or as `GenerationRefused`/`UnusualActivity`
   read straight out of a parsed RPC reply (a real policy/quota refusal, after
   submit).

## 4. Exact safe plan (no step here submits anything paid)

**Gate 0 — disk headroom (owner decision, outside this task).** Free at least
~1–2 GB (start with the ~550 MB reclaimable Docker build cache/images) before any
Chrome start on this host; the current 932 MB free is too tight to safely run a
390 MB+ profile plus Chrome's working set without risking the shared host.

**Gate 1 — one zero-cost CDP read (next task, owner go, no generation).** Once disk
headroom exists: start `sw-xvfb.service` then `sw-chrome@default.service` (both
already defined, already used by this exact profile before), open the project URL
already on record for this profile, and over CDP read `document.title` +
`document.body.innerText` (first ~300 chars) plus a selector-count probe for
`READY`, `BOX`, `COMPOSER`, `SUBMIT` from §3. This settles, with evidence, whether
(a) the account is currently signed in and (b) the selector contract above still
matches the live page, or has drifted (in which case the fix is updating the
selector module, not re-authenticating). Stop both units again afterward — lazy
start/stop, not a resident browser.

**Gate 2 — install the driver as a dependency, not a rewrite.** `studiowright` is
MIT-licensed (compatible with spec §2.E's allowed-license list) and already
implements §3 end-to-end. Building a from-scratch Playwright/CDP driver inside
`flow-gateway-independent` would both duplicate ~50 KB of already-working,
publicly-maintained selector/RPC logic and reintroduce exactly the "selector drift"
maintenance burden the skill warns about. Plan: add `studiowright` as a declared,
licensed dependency (`pyproject.toml`), build its venv/package on the browser host
(a disk-budgeted, reversible install — not a code copy from any forbidden source),
and point its `STUDIOWRIGHT_HOME`/profile at the **existing** `default` profile
rather than creating a second one.

**Gate 3 — one real driver behind the existing idempotency layer.** Implement the
concrete backend below; wire it in place of `SyntheticBillingBackend` behind the
*unmodified* `BillingGateway.submit()` idempotency/conflict/concurrency guarantees
already shipped in this checkpoint. No change to `idempotency.py` is required.

**Gate 4 — the one owner-approved test generation happens in a *separate* task**,
explicitly, with `max_credits`/dry-run guards engaged first (`sw video --dry-run`
reports the credit price with nothing submitted), and only after Gates 0–2 are
green. This task deliberately stops short of that step.

## 5. Concrete interfaces (for Slice 4, to be implemented in a follow-up task)

```python
# src/flow_gateway_independent/flow_driver.py  (new module; not yet implemented)

from dataclasses import dataclass
from typing import Literal

@dataclass(frozen=True)
class VideoGenerationRequest:
    prompt: str
    model: str
    mode: Literal["frames", "ingredients"]
    aspect: str
    resolution: str
    duration_s: int
    count: int = 1
    project_id: str | None = None          # None -> profile's default project
    max_credits: int | None = None          # hard cap; None means "ask owner first"
    dry_run: bool = False                   # True -> price check only, never submits

@dataclass(frozen=True)
class VideoGenerationResult:
    media_id: str
    video_url: str                          # signed, time-limited
    image_thumbnail_url: str | None
    workflow_id: str | None
    credits_spent: int | None               # None when the provider didn't report it

class FlowDriverError(Exception): ...
class FlowNotReady(FlowDriverError): ...        # selector/UI contract mismatch or real sign-out
class FlowGenerationRefused(FlowDriverError): ... # provider-side policy/quota refusal, post-submit
class FlowUnusualActivity(FlowDriverError): ...   # provider bot-detection refusal; must trigger pacing cooldown

class FlowBrowserBackend:
    """Implements BillingGateway's backend contract: execute(key, payload) -> dict.

    One instance per configured account/profile (spec AC3: exactly one for MVP).
    Never spawns a second browser for the same profile; serialises calls for that
    profile (a real Chrome profile is already single-writer).
    """

    def __init__(self, profile: str, studiowright_home: str) -> None: ...

    async def execute(
        self, idempotency_key: str, payload: VideoGenerationRequest
    ) -> VideoGenerationResult:
        """The only paid path. Raises FlowGenerationRefused/FlowUnusualActivity on a
        real provider refusal (maps to a terminal idempotency-store result, never a
        silent retry); raises FlowNotReady before anything is submitted (maps to the
        existing durable UNKNOWN state only if the submit itself was ambiguous, per
        spec §2.D's owner requirement — a pre-submit readiness failure is a clean
        failure, not UNKNOWN, because nothing was sent)."""

    async def check_ui_contract(self) -> "DoctorReport":
        """Zero-spend selector/account health check — thin wrapper over the
        installed tool's own `doctor` operation. Safe to call on any schedule."""

    async def account_status(self) -> "AccountStatus":
        """Zero-browser, filesystem-only check: does the configured profile's
        Chrome Preferences show a completed Google sign-in? Never returns the
        email/gaia id itself, only booleans/timestamps."""

@dataclass(frozen=True)
class DoctorReport:
    ok: bool
    checks: list[dict]          # [{"name": "...", "status": "pass|fail", "detail": "..."}]
    screenshots: list[str]      # paths only, never embedded/transmitted as bytes by default

@dataclass(frozen=True)
class AccountStatus:
    profile: str
    signed_in: bool
    checked_at: float
```

`BillingGateway.submit()` stays exactly as implemented; only
`SyntheticBillingBackend` is swapped for `FlowBrowserBackend` behind the same
`execute(key, payload) -> dict` seam the README already names.

## 6. Open items that need the owner, not this task

1. Approve freeing ~1–2 GB on `webdock-agy` (Docker build cache/images first) before
   any Chrome start.
2. Approve the single zero-cost Gate 1 CDP read (no generation) as its own next
   task.
3. Approve adding `studiowright` (MIT) as a declared dependency per spec §2.E.
4. Only after 1–3: approve the one real test generation, with `max_credits` set and
   `--dry-run` priced first.
