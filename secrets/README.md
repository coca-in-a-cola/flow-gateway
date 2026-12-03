# Local secrets directory (git-ignored)

Nothing under this directory is committed (see `.gitignore`: `secrets/*`
except this file). Place the gateway's bearer-token file here for local
runs, e.g.:

```
secrets/gateway-bearer-token.txt
```

Requirements enforced by `flow_gateway_independent.auth.load_bearer_token`:

- the file must exist and be non-empty;
- the file's mode must not grant group or other read/write/exec
  (`chmod 600 secrets/gateway-bearer-token.txt`);
- the gateway never generates this value itself in a non-test context --
  the owner creates it (e.g. `openssl rand -hex 32 > secrets/gateway-bearer-token.txt`).
