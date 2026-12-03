"""Unit tests: AC3, single-account restriction, Slice 1.

No HTTP involved -- this exercises the configuration layer directly, which
the behavioral spec explicitly allows the panel/API around it to stub in
Slice 1 as long as the underlying restriction is real and enforced.
"""

from __future__ import annotations

import pytest

from flow_gateway_independent.config import (
    SINGLE_ACCOUNT_LIMIT_MESSAGE,
    AccountSlotConfig,
    GatewayConfig,
    SingleAccountLimitError,
    load_gateway_config,
)


def _slot(account_id: str) -> AccountSlotConfig:
    return AccountSlotConfig(account_id=account_id, chrome_profile_dir=f"/tmp/chrome-profiles/{account_id}")


def test_first_account_is_accepted() -> None:
    config = GatewayConfig()
    updated = config.with_account_added(_slot("primary"))
    assert len(updated.accounts) == 1
    assert updated.accounts[0].account_id == "primary"


def test_second_account_is_rejected_with_explicit_message() -> None:
    config = GatewayConfig().with_account_added(_slot("primary"))

    with pytest.raises(SingleAccountLimitError) as excinfo:
        config.with_account_added(_slot("secondary"))

    assert str(excinfo.value) == SINGLE_ACCOUNT_LIMIT_MESSAGE
    # The existing slot must be untouched, not silently replaced.
    assert config.accounts[0].account_id == "primary"


def test_load_gateway_config_accepts_single_account_file(tmp_path) -> None:
    config_file = tmp_path / "gateway.toml"
    config_file.write_text(
        '[[accounts]]\naccount_id = "primary"\nchrome_profile_dir = "/tmp/chrome-profiles/primary"\n',
        encoding="utf-8",
    )
    config = load_gateway_config(config_file)
    assert len(config.accounts) == 1


def test_load_gateway_config_rejects_two_accounts_in_file(tmp_path) -> None:
    config_file = tmp_path / "gateway.toml"
    config_file.write_text(
        '[[accounts]]\naccount_id = "primary"\nchrome_profile_dir = "/tmp/chrome-profiles/primary"\n\n'
        '[[accounts]]\naccount_id = "secondary"\nchrome_profile_dir = "/tmp/chrome-profiles/secondary"\n',
        encoding="utf-8",
    )
    with pytest.raises(SingleAccountLimitError):
        load_gateway_config(config_file)
