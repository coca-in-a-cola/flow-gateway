"""Gateway configuration: exactly one account slot for the Slice-1 MVP.

Behavioral source: docs/behavioral_spec.txt section 2.B and AC3.

The data model intentionally supports a *list* of account slots (so that
raising the limit later is a config change, not an architectural rewrite),
but the MVP hard-caps that list at length 1 and rejects any attempt to grow
it past 1 with an explicit, human-readable error -- it must not silently
truncate or replace the existing slot.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

#: Exact owner-facing error text mandated by the spec (section 2.B / AC3).
SINGLE_ACCOUNT_LIMIT_MESSAGE = "MVP ограничен одним аккаунтом"

#: Hard MVP ceiling. Raising this is a deliberate, future, non-Slice-1 change.
MAX_ACCOUNTS_MVP = 1


class AccountSlotConfig(BaseModel):
    """One external-account slot.

    Only the fields needed to prove slot identity/isolation-readiness for
    Slice 1 are modeled here; real Chrome-profile wiring is explicitly out
    of scope for this slice (spec section 6, Slice 4).
    """

    model_config = ConfigDict(frozen=True)

    account_id: str = Field(min_length=1, description="Owner-chosen stable identifier for the external account.")
    chrome_profile_dir: str = Field(
        min_length=1,
        description=(
            "Dedicated, non-shared Chrome user-data-dir for this account slot. "
            "Must not be the host's default/shared profile directory."
        ),
    )


class SingleAccountLimitError(ValueError):
    """Raised when a caller tries to push the account slot list past the MVP cap."""

    def __init__(self, message: str = SINGLE_ACCOUNT_LIMIT_MESSAGE) -> None:
        super().__init__(message)


class GatewayConfig(BaseModel):
    """Top-level gateway configuration for Slice 1."""

    model_config = ConfigDict(frozen=True)

    accounts: tuple[AccountSlotConfig, ...] = Field(default_factory=tuple, max_length=MAX_ACCOUNTS_MVP)

    def with_account_added(self, new_account: AccountSlotConfig) -> "GatewayConfig":
        """Return a new config with ``new_account`` appended.

        Raises ``SingleAccountLimitError`` instead of accepting a second
        account slot. The existing slot (if any) is left untouched: this
        function never truncates or replaces it, it only ever refuses.
        """
        if len(self.accounts) >= MAX_ACCOUNTS_MVP:
            raise SingleAccountLimitError()
        return GatewayConfig(accounts=self.accounts + (new_account,))


def load_gateway_config(path: str | Path) -> GatewayConfig:
    """Load a ``GatewayConfig`` from a TOML file.

    Expected shape (see ``config/gateway.example.toml``)::

        [[accounts]]
        account_id = "primary"
        chrome_profile_dir = "/var/lib/flow-gateway/chrome-profiles/primary"

    A file defining more than ``MAX_ACCOUNTS_MVP`` accounts up front is
    rejected the same way a runtime "add account" call is (spec AC3): this
    is a config-time, not request-time, enforcement point, but it is the
    same invariant.
    """
    config_path = Path(path)
    raw = tomllib.loads(config_path.read_text(encoding="utf-8"))
    accounts_raw = raw.get("accounts", [])
    if len(accounts_raw) > MAX_ACCOUNTS_MVP:
        raise SingleAccountLimitError()
    accounts = tuple(AccountSlotConfig(**entry) for entry in accounts_raw)
    return GatewayConfig(accounts=accounts)
