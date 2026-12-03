"""Unit tests: owner-only bearer token file handling, Slice 1."""

from __future__ import annotations

import pytest

from flow_gateway_independent.auth import BearerTokenFileError, load_bearer_token


def test_rejects_world_readable_token_file(tmp_path) -> None:
    token_file = tmp_path / "token.txt"
    token_file.write_text("super-secret-value\n", encoding="utf-8")
    token_file.chmod(0o644)  # group/other readable -> must be refused

    with pytest.raises(BearerTokenFileError):
        load_bearer_token(token_file)


def test_rejects_missing_file(tmp_path) -> None:
    with pytest.raises(BearerTokenFileError):
        load_bearer_token(tmp_path / "does-not-exist.txt")


def test_rejects_empty_file(tmp_path) -> None:
    token_file = tmp_path / "token.txt"
    token_file.write_text("", encoding="utf-8")
    token_file.chmod(0o600)

    with pytest.raises(BearerTokenFileError):
        load_bearer_token(token_file)


def test_loads_owner_only_token_file(tmp_path) -> None:
    token_file = tmp_path / "token.txt"
    token_file.write_text("a-fake-test-token\n", encoding="utf-8")
    token_file.chmod(0o600)

    token = load_bearer_token(token_file)
    assert token.value == "a-fake-test-token"
    assert token.matches("a-fake-test-token")
    assert not token.matches("something-else")
    assert not token.matches(None)
