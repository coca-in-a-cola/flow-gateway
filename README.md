# Flow Gateway (independent) — Slice 1

Independent, clean-room implementation of an MCP Flow Gateway. Built
**exclusively** from `docs/behavioral_spec.txt`; see that document's
section 0 for the clean-room boundary this project is bound by. No code,
file layout, names, fixtures, or history from any prior/upstream
implementation were read or reused — see the top-level task brief
(`Task: t_ca5fa629`) for the owner's independent-project decision.

## What Slice 1 proves

Per `docs/behavioral_spec.txt` section 6 ("СЛЕДУЮЩИЙ ИМПЛЕМЕНТИРУЕМЫЙ СЛАЙС"),
this slice is a minimal skeleton proving AC1–AC3 only:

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

Billing, budgets, idempotency, and real Chrome-profile automation are
**explicitly out of scope** for this slice (spec sections 4 and 6, Slices
2–4) and are not implemented here.

## Project layout

```
src/flow_gateway_independent/
  config.py    # single-account-slot config model + loader (AC3)
  auth.py      # owner-only bearer token file loader (AC2)
  app.py       # real MCP server + HTTPS ASGI app + plain-HTTP rejection ASGI app (AC1/AC2)
  runtime.py   # entrypoint: runs both listeners with uvicorn, TLS on the HTTPS one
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

This is a **local, verified development checkpoint of Slice 1 only** — it
is explicitly **not** production-ready, not deployed, and not pushed to
any remote. AC4–AC11 are out of scope for this slice (see
`docs/behavioral_spec.txt` section 6).
