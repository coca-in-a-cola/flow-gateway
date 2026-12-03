# Dependency licenses

Generated with `pip-licenses` against the project's own virtualenv
(`.venv/bin/pip-licenses --format=markdown --with-urls --order=license`),
run 2026-12-03, re-run after adding `websockets` for the Slice 4 Flow
driver (same day). Re-run that command any time dependencies change; this
file is a snapshot, not a guarantee about future installs.

Behavioral source: `docs/behavioral_spec.txt` section 2.E / AC11 — only
licenses compatible with independent commercial/open use are allowed
(MIT, BSD-2/3-Clause, Apache-2.0, ISC and equivalents); GPL/AGPL/LGPL-class
copyleft licenses are disallowed without separate written owner sign-off.

## Direct dependencies (declared in `pyproject.toml`)

| Package | Version | License | Role |
|---|---|---|---|
| `mcp` | 2.3.0 | MIT | Official Model Context Protocol SDK — server + client transport |
| `pydantic` | 2.14.4 | MIT | Config/data models (`GatewayConfig`, `AccountSlotConfig`) |
| `websockets` | 17.4 | BSD-3-Clause | CDP JSON-RPC-over-WebSocket transport for `flow_driver.py` (Slice 4) |

Dev/test-only extras (`pip install -e ".[dev]"`):

| Package | Version | License | Role |
|---|---|---|---|
| `pytest` | 8.4.2 | MIT | Test runner |
| `pytest-asyncio` | 0.26.0 | Apache-2.0 | Async test support |
| `pip-licenses` | 5.5.5 | MIT | Generates this report |

All direct dependencies use permissive licenses (MIT/Apache-2.0). No
copyleft (GPL/AGPL/LGPL) dependency is used, declared, or required.

## Full transitive closure (everything actually installed)

| Name | Version | License |
|---|---|---|
| opentelemetry-api | 1.45.3 | Apache-2.0 |
| pytest-asyncio | 0.26.0 | Apache-2.0 |
| python-multipart | 0.0.34 | Apache-2.0 |
| packaging | 26.4 | Apache-2.0 OR BSD-2-Clause |
| cryptography | 51.0.0 | Apache-2.0 OR BSD-3-Clause |
| Pygments | 2.21.0 | BSD-2-Clause |
| click | 8.5.1 | BSD-3-Clause |
| httpcore2 | 2.17.1 | BSD-3-Clause |
| httpx2 | 2.17.1 | BSD-3-Clause |
| idna | 3.20 | BSD-3-Clause |
| pycparser | 3.12 | BSD-3-Clause |
| sse-starlette | 3.7.1 | BSD-3-Clause |
| starlette | 1.10.0 | BSD-3-Clause |
| uvicorn | 0.55.0 | BSD-3-Clause |
| websockets | 17.4 | BSD-3-Clause |
| PyJWT | 2.15.1 | MIT |
| annotated-types | 0.8.0 | MIT |
| anyio | 4.16.0 | MIT |
| attrs | 26.1.0 | MIT |
| iniconfig | 2.3.1 | MIT |
| jsonschema | 4.26.0 | MIT |
| jsonschema-specifications | 2025.9.1 | MIT |
| pydantic | 2.14.4 | MIT |
| pydantic_core | 2.50.5 | MIT |
| referencing | 0.37.0 | MIT |
| rpds-py | 2026.9.1 | MIT |
| truststore | 0.10.5 | MIT |
| typing-inspection | 0.4.5 | MIT |
| h11 | 0.16.0 | MIT License |
| mcp | 2.3.0 | MIT License |
| mcp-types | 2.3.0 | MIT License |
| pluggy | 1.7.0 | MIT License |
| pytest | 8.4.2 | MIT License |
| cffi | 2.1.1 | MIT-0 |
| typing_extensions | 4.16.0 | PSF-2.0 |

`flow-gateway-independent` itself (this project) is unpublished/proprietary
(`LicenseRef-Proprietary` — owner's project, not released under an open
license by this slice).

## Conclusion

No GPL/AGPL/LGPL or other copyleft license appears anywhere in the
transitive dependency closure as of this report. AC11 is satisfied for
Slice 1: a report exists, lists direct dependencies, and contains no
disallowed license.

## Slice 4 provenance note — StudioWright checked, NOT taken as a dependency

`studiowright` (github.com/umutkocak/studiowright) was inspected read-only
on the owner's `webdock-agy` host at the version installed there
(`v0.2.13`, matching its own `origin/HEAD`): `LICENSE` is a standard MIT
license (Copyright (c) 2026 Umut Koçak) — compatible with the spec's
allow-list, and it is explicitly *not* the forbidden prior project this
repository is bound not to read (that is the old/upstream `flow-gateway`,
a separate project never opened by this work). It was not added as a
`pyproject.toml` dependency: its own selector module
(`studiowright.flow.selectors`) still pins Flow's composer to the retired
`flow-prompt-box` element, which the live page no longer serves (see
`docs/slice4_driver_plan.md` and `flow_driver.py`'s module docstring), so
depending on it for the actual submit path would either silently fail or
drive a stale element. `flow_driver.py` instead implements the CDP
interaction directly against the owner-confirmed live selector contract.
