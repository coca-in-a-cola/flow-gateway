# Flow Gateway (independent)

**Текущее руководство пользователя и оператора:** [docs/USER_GUIDE_RU.md](docs/USER_GUIDE_RU.md) — подключение, фактическое состояние production и эксплуатация. Разделы ниже о Slice 1, тестовом backend и первых проверках являются историческими и не описывают текущее состояние production.

Independent, clean-room implementation of an MCP Flow Gateway. Built
**exclusively** from `docs/behavioral_spec.txt`; see that document's
section 0 for the clean-room boundary this project is bound by. No code,
file layout, names, fixtures, or history from any prior/upstream
implementation were read or reused — see the top-level task brief
(`Task: t_ca5fa629`) for the owner's independent-project decision.

## What this checkpoint proves

Per `docs/behavioral_spec.txt` section 6 ("СЛЕДУЮЩИЙ ИМПЛЕМЕНТИРУЕМЫЙ СЛАЙС"),
Slice 1 proves AC1–AC3 on a minimal skeleton:

- **AC1** — the MCP endpoint is served only over HTTPS. A second, separate
  plain-HTTP listener never touches MCP machinery and answers every
  request (including ones aimed at the MCP path) with an explicit `426`
  pointing at the HTTPS URL.
- **AC2** — every request to the MCP endpoint is gated by a bearer token
  read from an owner-only (`chmod 600`) local file. Missing or wrong token
  → `401`. This is a real Starlette ASGI app on top of the official `mcp`
  Python SDK's Streamable HTTP transport (`mcp.server.mcpserver.MCPServer`)
  — not a mock.
- **AC3** — the account-slot configuration hard-caps at exactly one
  account. Adding a second is rejected with the exact owner-mandated
  message `MVP ограничен одним аккаунтом`, whether via the in-memory
  config API or a TOML file defining two accounts up front.

On top of that, by the owner's explicit task brief, this checkpoint also
implements the idempotent-paid-operation behavior of spec section 2.D /
AC7–AC9, ahead of the budget-and-panel Slice 2:

- **AC7** — a paid operation submitted through the MCP tool
  `submit_billable_operation` with a client idempotency key is executed
  at most once for that key; a repeat with the same key and the same
  payload replays the stored terminal result (success *or* failure)
  without a second execution.
- **AC8** — a repeat with the same key but a *different* payload is
  rejected with the exact message `конфликт идемпотентного ключа`
  instead of being executed.
- **AC9** — the idempotency mapping is a real SQLite file, so it survives
  a process restart; a prior success is still a cache hit afterwards.
- **Owner's extra requirement for this checkpoint**: an ambiguous backend
  outcome (the paid side effect may or may not have happened — e.g. a
  crash mid-submission, or the backend call itself signalling an
  indeterminate result) is recorded as a durable `UNKNOWN` state and is
  **never** retried automatically, by this process or a fresh one after
  restart. A concurrent claim on the same key — whether a second
  coroutine in this process or a request handled by a completely
  separate OS process sharing the same store file — is also refused
  rather than executed a second time.

In the original checkpoint no real paid call existed.
`SyntheticBillingBackend` (`src/flow_gateway_independent/billing.py`) is
an explicit, local, in-process test double; it never calls, and never
pretends to call, Flow generation or any other real paid upstream. At that
checkpoint browser-driven Flow automation had not yet been implemented.

Budget enforcement/panel (spec Slice 2) and the real Chrome-profile
session (spec Slice 4) remain **out of scope** for this checkpoint.

## Project layout

```
src/flow_gateway_independent/
  config.py       # single-account-slot config model + loader (AC3)
  auth.py         # owner-only bearer token file loader (AC2)
  idempotency.py  # durable SQLite idempotency store (AC7-AC9, durable UNKNOWN)
  billing.py      # SyntheticBillingBackend (NOT real Flow) + BillingGateway
  app.py          # real MCP server + HTTPS ASGI app + plain-HTTP rejection app (AC1/AC2/AC7-AC9)
  runtime.py      # entrypoint: runs both listeners with uvicorn, TLS on the HTTPS one
scripts/gen_dev_cert.sh   # local-dev-only self-signed cert generator (not for production)
config/gateway.example.toml  # config template, no secrets
secrets/README.md           # where the real bearer-token file goes (git-ignored)
tests/                       # real integration + unit tests (see below)
docs/behavioral_spec.txt     # the single source of truth for this project
```

## Reproducible development dependencies

`pylock.toml` pins the runtime and `dev` dependency closure, including wheel
hashes, for CPython 3.11 on Linux x86_64. It was generated against public PyPI
using pip 26.3: `python -m pip --isolated lock --only-deps '.[dev]' -o pylock.toml`.
Pip's lock support is experimental and the lock is platform-specific; regenerate
and test it for other Python versions or platforms. The project itself and its
build dependencies are not included in the lock.

To reproduce this environment in a fresh virtual environment:

```bash
python3.11 -m venv .venv
.venv/bin/python -m pip install 'pip==26.3'
.venv/bin/python -m pip --isolated install -r pylock.toml
.venv/bin/python -m pip --isolated install --no-deps -e .
.venv/bin/python -m pip check
.venv/bin/python -m pytest -q
```

Regenerating the lock resolves current versions; it need not reproduce the same
lock. Installing the lock does not pin the isolated build backend dependencies.

## Running it locally (development only)

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"

# 1. Generate a local dev-only self-signed TLS cert (NOT for production):
scripts/gen_dev_cert.sh ./dev-certs

# 2. Create your own gateway bearer token file (owner-only):
openssl rand -hex 32 > secrets/gateway-bearer-token.txt
chmod 600 secrets/gateway-bearer-token.txt

# 3. Run both listeners (HTTPS MCP + plain-HTTP rejector):
.venv/bin/python -m flow_gateway_independent.runtime \
  --https-port 8443 --http-port 8080 \
  --tls-certfile ./dev-certs/localhost.crt \
  --tls-keyfile ./dev-certs/localhost.key \
  --bearer-token-file ./secrets/gateway-bearer-token.txt
```

In production, Caddy terminates public HTTPS and connects to the application's
loopback HTTPS listener at `127.0.0.1:18763`. The separate plain-HTTP
listener on `127.0.0.1:18764` returns `426`; it is not the Caddy upstream.
See the operator guide for the current topology and verification procedure.

## Operator console (read-only)

`python -m flow_gateway_independent.console` serves the standalone status page
on `127.0.0.1:6081`, with `/healthz` and `/api/status.json`. The console has
no authentication of its own: keep it loopback-only behind the existing Caddy
HTTP basic-auth route; `/mcp` remains separate. It reads the service unit,
`/var/lib/flow-gateway-python/clients.json`, and the SQLite ledger using
`mode=ro`. `FLOW_CONSOLE_REGISTRY` and `FLOW_CONSOLE_LEDGER` override paths.
Missing, inaccessible or corrupt sources are marked degraded. Calendar totals
are UTC and subject to ledger retention; per-client limits use rolling 24-hour
and 30-day usage windows. Recent ledger entries cannot always supply
attribution, candidate count or size; unavailable values are shown as such.

`deploy/flow-console.service` is an uninstalled template: replace `RELEASE_SHA`
with the installed console revision, ensure its venv is prepared, then install
and enable the unit during a separately authorized deployment. It uses the
existing gateway service identity to read its private files. This change does
not install, enable, or start it and does not change Caddy.

## Tests

```bash
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest -v
```

Tests start the real ASGI apps with `uvicorn` on free local ports with a
real self-signed dev cert, and drive the real `mcp` SDK client transport
end to end (no mocked MCP protocol). Fake token/account values exist only
inside test fixtures.

## Dependency licenses & secrets

- See `LICENSES.md` for the generated dependency license report.
- Secrets never live in this repository; see `secrets/README.md` and
  `.gitignore`. A dedicated secret-history scan (gitleaks/trufflehog-class
  tool) across full git history is required before any `push` of this
  repository, per the behavioral spec (section 2.E / AC10) — not yet run
  as part of this local checkpoint.

## Status

This started as a **local, verified development checkpoint** covering
Slice 1 (AC1–AC3) plus the idempotent-paid-operation behavior (AC7–AC9,
plus the owner's durable-UNKNOWN/no-auto-retry requirement), and now also
includes the real Flow-driving backend (`flow_driver.py`,
`FlowBrowserBackend`) described below, which **is deployed** to one
production host behind a real HTTPS reverse proxy — see
`docs/slice8_production_deploy_and_live_verification.md` for the deploy
procedure and the first independently-verified real success (real WEBP
bytes, sha256-matched, idempotent replay proven). AC4–AC6 and AC10–AC11
remain out of scope for this checkpoint (see `docs/behavioral_spec.txt`
section 6). At the time of the Slice 8 checkpoint, production had 1 confirmed
`SUCCEEDED` call and 5 durable `UNKNOWN` calls (never auto-retried); for
current measured counts see the operator guide.

Slice 8's own "intermittent Flow-side variability" conclusion for those
`UNKNOWN` rows was not actually checkable from this module's own
evidence: `Network.enable` had been held off since `b66832f` (a prior
sanitizer gap), so every ambiguous-outcome diagnostics file on disk shows
`"network_sample": []`. **Slice 9** (`docs/slice9_network_diagnostics_hardening.md`)
closes that specific, cited gap — hardens `sanitize_request_url()` to
also redact opaque/identifier-shaped PATH segments (not just the query
string) and re-enables `Network.enable` — so the *next* ambiguous
outcome, if any, has real, sanitized network evidence to check that
theory against instead of requiring fresh manual CDP forensics. It does
not retry, replay, or claim to have explained any of the 5 existing
`UNKNOWN` rows.

Pushed to `origin` branch `work/independent`; full git history was
scanned with `gitleaks` immediately before each push with zero findings
(spec section 2.E / AC10).

## Next step toward a live Flow-generation driver

Implemented in this checkpoint: `src/flow_gateway_independent/flow_driver.py`
(`FlowBrowserBackend`), a real CDP-driven adapter behind the *unmodified*
`BillingGateway.submit()` seam — `billing.py`'s type hint widened from
`SyntheticBillingBackend` to a `PaidBackend` protocol so either backend can
be wired in, but the idempotency/conflict/concurrency guarantees themselves
are untouched. It drives Flow's live composer
(`flow-creative-agent-prompt-box [contenteditable=true]`, confirmed live by
the owner — the retired `flow-prompt-box` is gone) via genuine CDP `Input`
events (`Input.dispatchMouseEvent`, `Input.insertText`), correlates
specifically the *new* result against a DOM baseline taken before submit,
and returns a clean, replayable `"failed"` for every pre-submit refusal
(not-ready page, forced un-closeable agent-mode surface, an unconfirmed
cost warning, an invalid/over-the-cap payload) or raises
`FlowAmbiguousResult` — turned by the untouched `BillingGateway` into a
durable UNKNOWN — only when a submit was *actually dispatched* and its
outcome cannot be confidently determined (no new result, more than one
candidate, or a parsed provider refusal).

Proven so far, all locally, all offline (`tests/test_flow_driver_synthetic.py`,
`tests/test_flow_driver_mcp_integration.py`, 9 new tests, 43/43 total
passing): the contract-check/insert/click/correlate code path against an
in-process fake CDP double, including that a single `execute()` call never
dispatches more than one submit click even under concurrent calls on one
profile, and a real local round trip through the actual `mcp` SDK client
transport exercising `FlowBrowserBackend` through the live
`submit_billable_operation` tool. **No live browser, no real Flow traffic,
and no spend occurred in this checkpoint** — see
`docs/slice4_driver_plan.md` (left uncommitted/untracked on purpose, for
owner review before inclusion) for the recon this was based on, and the
owner's task brief for the one separately-authorized live test.
