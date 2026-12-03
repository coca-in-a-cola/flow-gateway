# Flow Gateway (independent) — Slice 1 + idempotent paid operations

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

**No real paid call exists anywhere in this repository.**
`SyntheticBillingBackend` (`src/flow_gateway_independent/billing.py`) is
an explicit, local, in-process test double; it never calls, and never
pretends to call, Flow generation or any other real paid upstream. Real
browser-driven Flow automation is not implemented here — see "Next step"
below.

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

Production TLS termination is expected to use a real CA certificate for
the same `--tls-certfile`/`--tls-keyfile` flags, or an external
TLS-terminating reverse proxy in front of this localhost bind address —
neither is implemented or deployed by this slice (spec section 4, F6).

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

This is a **local, verified development checkpoint** covering Slice 1
(AC1–AC3) plus the idempotent-paid-operation behavior (AC7–AC9, plus the
owner's durable-UNKNOWN/no-auto-retry requirement). It is explicitly
**not** production-ready and not deployed. AC4–AC6 and AC10–AC11 remain
out of scope for this checkpoint (see `docs/behavioral_spec.txt` section 6).

Pushed to `origin` branch `work/independent`; full git history was
scanned with `gitleaks` immediately before each push with zero findings
(spec section 2.E / AC10).

## Next step toward a live Flow-generation driver

The owner's stated priority is real Flow generation through MCP, not
further infrastructure. The idempotency layer in this checkpoint is
deliberately backend-agnostic: `BillingGateway.submit()` calls exactly
one backend method, `execute(idempotency_key, payload) -> dict`. The
concrete next step is a **Slice 4** backend implementing that same
method against the owner's single real Chrome-profile session (spec
section 2.B / AC4), wired in place of `SyntheticBillingBackend` — no
change to the idempotency/conflict/concurrency guarantees above is
required to do this. That real driver is **not implemented or attempted
in this checkpoint**: no real paid Flow call has been made, and none of
this repository's test output should be read as evidence that Flow
generation works end to end. Building it requires an explicit owner
decision on the real account/session material to drive it with.
