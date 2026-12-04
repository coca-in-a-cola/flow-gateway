"""Unit coverage for the ``sanitize_request_url`` hardening (task
t_ca5fa629 follow-up -- root-cause work on the 6th durable UNKNOWN).

Both real ambiguous-outcome diagnostics files written under the OLD
sanitizer (``evidence/diagnostics/60f39b5b-....json`` and
``.../deploy-verify-t-ca5fa629-....json`` on ``webdock-agy``) show
``"network_sample": []`` -- the query/fragment-only strip left
``Network.enable`` held off entirely (see ``WebSocketCdpLink.open_tab``),
because this module's own production URL
(``https://flow.google.com/project/<project-id>``) carries its id as a
PATH segment, which the old sanitizer would not have redacted. These
tests pin down the new, broader redaction so ``Network.enable`` can be
safely re-enabled without that id (or any other opaque path segment)
ever reaching a diagnostics file on disk.
"""

from __future__ import annotations

from flow_gateway_independent.flow_driver import (
    _is_opaque_identifier_segment,
    sanitize_request_url,
)

# The real configured production project id, taken verbatim from this
# module's own docstrings/README -- not a secret (it already appears in
# the systemd unit's own ExecStart line and in public docs), used here
# only to prove the exact live incident shape is now redacted.
_REAL_PROJECT_ID = "25c36588-3ff6-464d-bbcf-66b79f4031ed"
_REAL_MEDIA_ID = "c1401492-684f-4390-a1b4-c3ffe1a922eb"


def test_query_and_fragment_still_stripped() -> None:
    """Non-regression: the pre-existing guarantee is unchanged."""
    sanitized = sanitize_request_url("https://flow.google.com/api/v1?token=secret#frag")
    assert "token" not in sanitized
    assert "secret" not in sanitized
    assert "frag" not in sanitized
    assert sanitized == "https://flow.google.com/api/v1"


def test_project_id_path_segment_is_redacted() -> None:
    """The exact live incident shape this follow-up fixes: a UUID-shaped
    project id embedded in the PATH, not the query string."""
    url = f"https://flow.google.com/project/{_REAL_PROJECT_ID}"
    sanitized = sanitize_request_url(url)
    assert _REAL_PROJECT_ID not in sanitized
    assert sanitized == "https://flow.google.com/project/<redacted>"


def test_media_id_path_segment_is_redacted() -> None:
    url = f"https://flow.google.com/media/{_REAL_MEDIA_ID}/download"
    sanitized = sanitize_request_url(url)
    assert _REAL_MEDIA_ID not in sanitized
    assert sanitized == "https://flow.google.com/media/<redacted>/download"


def test_ordinary_route_words_are_not_redacted() -> None:
    """Every known-safe allow-listed route word in this module's own
    canonical-project-identity shapes must survive untouched -- this is
    what keeps the diagnostic data useful at all."""
    url = "https://labs.google/fx/tools/flow/project/" + _REAL_PROJECT_ID
    sanitized = sanitize_request_url(url)
    assert sanitized == "https://labs.google/fx/tools/flow/project/<redacted>"
    for word in ("fx", "tools", "flow", "project"):
        assert word in sanitized


def test_short_numeric_segment_is_not_redacted() -> None:
    """A short, ordinary version-style segment (e.g. ``v1``, ``2026``)
    must not be caught by the 16+-char opaque-segment rule."""
    sanitized = sanitize_request_url("https://flow.google.com/api/v1/2026/status")
    assert sanitized == "https://flow.google.com/api/v1/2026/status"


def test_long_digit_free_word_is_not_redacted() -> None:
    """A long English path word with no digit must not be mistaken for
    an opaque token -- only digit-bearing 16+-char segments are opaque."""
    long_word = "internationalization"  # 21 chars, no digit
    assert len(long_word) >= 16
    assert not _is_opaque_identifier_segment(long_word)
    sanitized = sanitize_request_url(f"https://flow.google.com/{long_word}")
    assert long_word in sanitized


def test_long_hex_session_token_is_redacted() -> None:
    """A non-UUID but still opaque (long, digit-bearing) token -- e.g. a
    bare hex session/request id in the path -- is also caught, not only
    the canonical UUID shape."""
    # Not a real credential, not a plausible one either -- a fixed,
    # deliberately low-entropy fake fixture value, not fetched/generated
    # at runtime. gitleaks:allow (generic-api-key false positive: this is
    # a test fixture literal, never an actual secret).
    opaque_segment = "a1a1a1a1a1a1a1a1"  # 16 hex chars, no dashes, repeating
    sanitized = sanitize_request_url(f"https://flow.google.com/session/{opaque_segment}")
    assert opaque_segment not in sanitized
    assert sanitized == "https://flow.google.com/session/<redacted>"


def test_unparseable_url_falls_back_to_placeholder() -> None:
    # A malformed IPv6-literal host is the one shape ``urlsplit`` itself
    # raises on (unparseable, not merely unusual) -- real network URLs
    # from a page's own requests never have Python's own parser reject
    # them like this, but the fallback must still never let a raised
    # exception propagate into the diagnostics write path.
    assert sanitize_request_url("http://[bad") == "<unparseable>"


def test_root_path_is_unaffected() -> None:
    assert sanitize_request_url("https://flow.google.com/") == "https://flow.google.com/"
    assert sanitize_request_url("https://flow.google.com") == "https://flow.google.com"
