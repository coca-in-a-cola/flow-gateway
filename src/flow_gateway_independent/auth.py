"""Gateway bearer token loaded from an owner-only local file.

Behavioral source: docs/behavioral_spec.txt section 2.A ("Каждый запрос к
MCP-эндпоинту требует собственной аутентификации шлюза (API-ключ/bearer-токен
...)") and section 2.E (secrets live only in a local, git-ignored store).

This module never generates a fake/placeholder token for production use: it
only reads whatever the owner actually placed on disk, and refuses to start
on a missing, empty, or world/group-readable file. Tests are the only place
a token value is synthesized.
"""

from __future__ import annotations

import stat
from dataclasses import dataclass
from pathlib import Path

#: Bits that must not be set on the token file (group/other read/write/exec).
_FORBIDDEN_MODE_BITS = stat.S_IRWXG | stat.S_IRWXO


class BearerTokenFileError(RuntimeError):
    """The gateway bearer-token file is missing, empty, or insecurely permissioned."""


@dataclass(frozen=True)
class GatewayBearerToken:
    """A bearer token value loaded from an owner-only file on disk."""

    value: str

    def matches(self, presented: str | None) -> bool:
        """Constant-time comparison against a presented header value."""
        if not presented:
            return False
        return _constant_time_eq(self.value, presented)


def _constant_time_eq(a: str, b: str) -> bool:
    # hmac.compare_digest is the real primitive for this; imported lazily to
    # keep this module's import-time surface small and explicit.
    import hmac

    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def load_bearer_token(path: str | Path) -> GatewayBearerToken:
    """Load the gateway bearer token from an owner-only file.

    Raises ``BearerTokenFileError`` if the file does not exist, is empty, or
    is readable/writable by anyone other than its owner.
    """
    token_path = Path(path)
    if not token_path.is_file():
        raise BearerTokenFileError(f"gateway bearer token file not found: {token_path}")

    mode = token_path.stat().st_mode
    if mode & _FORBIDDEN_MODE_BITS:
        raise BearerTokenFileError(
            f"gateway bearer token file {token_path} must be owner-only "
            f"(chmod 600); current mode is {oct(stat.S_IMODE(mode))}"
        )

    value = token_path.read_text(encoding="utf-8").strip()
    if not value:
        raise BearerTokenFileError(f"gateway bearer token file {token_path} is empty")

    return GatewayBearerToken(value=value)
