"""Regression tests for the canonical Flow project identity compare (task
t_ca5fa629 follow-up fix on top of commit ``2be0997``).

``2be0997`` introduced ``_verify_landed_path`` to catch a real incident (the
configured project URL silently landing on Flow's generic, id-less
application root) but compared raw PATH TEXT. The actually configured
production URL, ``https://labs.google/fx/tools/flow/project/<id>``,
legitimately redirects to ``https://flow.google.com/project/<id>`` -- same
project, same id, a genuinely different host AND path shape -- so the
text-only compare rejected every real submission as a false mismatch. That
is the demonstrable regression this file guards against.

These are pure, deterministic unit tests of the canonical-identity helpers
and of ``_verify_landed_path`` itself (with a stubbed ``evaluate`` standing
in for the real CDP round-trip) -- no real browser, no network, no
dependency on ``flow.google.com`` or ``labs.google`` actually being
reachable. The real-browser, real-redirect-mechanics coverage for the
generic-root incident itself remains in
``test_flow_driver_project_url_redirect.py``; this file is specifically
about the identity-compare LOGIC: the legitimate redirect, wrong ids, and
deceptive hosts.
"""

from __future__ import annotations

import json

import pytest

from flow_gateway_independent.flow_driver import (
    FlowProjectUrlMismatch,
    WebSocketCdpLink,
    _canonical_flow_project_id,
    _is_known_flow_production_host,
)

_LABS_URL = "https://labs.google/fx/tools/flow/project/abc123def"
_FLOW_URL_SAME_ID = "https://flow.google.com/project/abc123def"
_FLOW_URL_DIFFERENT_ID = "https://flow.google.com/project/zzz000zzz"


def _link_landing_on(host: str, path: str) -> WebSocketCdpLink:
    """A ``WebSocketCdpLink`` whose ``evaluate`` never touches a real
    websocket -- it just reports a fixed, fake ``location`` for whatever
    the production code evaluates against."""
    link = WebSocketCdpLink(websocket=None)

    async def _fake_evaluate(expression: str) -> str:
        assert "location.host" in expression or "location.pathname" in expression
        return json.dumps({"host": host, "path": path})

    link.evaluate = _fake_evaluate  # type: ignore[method-assign]
    return link


# ---------------------------------------------------------------------------
# Pure helper-function coverage
# ---------------------------------------------------------------------------


def test_canonical_id_matches_across_the_legitimate_redirect_shapes() -> None:
    labs_id = _canonical_flow_project_id("labs.google", "/fx/tools/flow/project/abc123def")
    flow_id = _canonical_flow_project_id("flow.google.com", "/project/abc123def")
    assert labs_id == flow_id == "abc123def"


def test_canonical_id_is_none_for_the_generic_root_incident_shape() -> None:
    # The ACTUAL original incident: flow.google.com with no project path at all.
    assert _canonical_flow_project_id("flow.google.com", "/") is None


def test_canonical_id_is_none_for_an_ambiguous_extra_path_segment() -> None:
    assert _canonical_flow_project_id("flow.google.com", "/project/abc123def/extra") is None


def test_canonical_id_is_none_for_an_unknown_host() -> None:
    assert _canonical_flow_project_id("evil.example", "/project/abc123def") is None


@pytest.mark.parametrize(
    "deceptive_host",
    [
        "flow.google.com.evil.example",  # suffix-spoof
        "evil.flow.google.com",  # subdomain-spoof
        "evil.example/flow.google.com",  # not a real host, just confusing text
        "xflow.google.com",
        "flow.google.com ",  # trailing whitespace -- must not be trimmed into a match
    ],
)
def test_deceptive_hosts_never_pass_the_exact_equality_check(deceptive_host: str) -> None:
    assert not _is_known_flow_production_host(deceptive_host)
    assert _canonical_flow_project_id(deceptive_host, "/project/abc123def") is None


def test_known_hosts_are_recognized() -> None:
    assert _is_known_flow_production_host("labs.google")
    assert _is_known_flow_production_host("flow.google.com")
    assert _is_known_flow_production_host("LABS.GOOGLE")  # case-insensitive host compare


# ---------------------------------------------------------------------------
# _verify_landed_path -- the actual regression and its fix
# ---------------------------------------------------------------------------


async def test_legitimate_labs_to_flow_redirect_with_same_id_is_accepted() -> None:
    """The exact regression: this must NOT raise."""
    link = _link_landing_on("flow.google.com", "/project/abc123def")
    await link._verify_landed_path(_LABS_URL)  # must not raise


async def test_direct_flow_url_with_no_redirect_still_works() -> None:
    link = _link_landing_on("flow.google.com", "/project/abc123def")
    await link._verify_landed_path(_FLOW_URL_SAME_ID)  # must not raise


async def test_wrong_project_id_after_redirect_fails_closed() -> None:
    link = _link_landing_on("flow.google.com", "/project/zzz000zzz")
    with pytest.raises(FlowProjectUrlMismatch) as excinfo:
        await link._verify_landed_path(_LABS_URL)
    message = str(excinfo.value)
    assert "abc123def" not in message
    assert "zzz000zzz" not in message


async def test_generic_root_incident_shape_still_fails_closed() -> None:
    """Non-regression: the ORIGINAL incident this module exists for --
    landing on the generic, id-less root -- must still be caught."""
    link = _link_landing_on("flow.google.com", "/")
    with pytest.raises(FlowProjectUrlMismatch):
        await link._verify_landed_path(_LABS_URL)


@pytest.mark.parametrize(
    "deceptive_host",
    [
        "flow.google.com.evil.example",
        "evil.example",
        "labs.google.evil.example",
    ],
)
async def test_deceptive_landed_host_fails_closed_even_with_matching_id(deceptive_host: str) -> None:
    link = _link_landing_on(deceptive_host, "/project/abc123def")
    with pytest.raises(FlowProjectUrlMismatch) as excinfo:
        await link._verify_landed_path(_LABS_URL)
    assert deceptive_host not in str(excinfo.value)
    assert "abc123def" not in str(excinfo.value)


async def test_ambiguous_landed_path_on_a_known_host_fails_closed() -> None:
    """A known production host whose path doesn't exactly match ITS OWN
    required shape (extra trailing segment) is ambiguous, not a pass."""
    link = _link_landing_on("flow.google.com", "/project/abc123def/edit")
    with pytest.raises(FlowProjectUrlMismatch):
        await link._verify_landed_path(_LABS_URL)


async def test_bare_root_configured_url_skips_the_check_entirely() -> None:
    link = _link_landing_on("anything.example", "/whatever")
    await link._verify_landed_path("https://labs.google")  # no path -- nothing to drift from


async def test_non_production_configured_host_keeps_the_prior_literal_path_behavior() -> None:
    """A configured URL whose host is outside the known production
    allow-list (e.g. a staging/self-hosted deployment, or this suite's own
    ``file://`` fixtures) keeps the original literal-path-containment
    compare unchanged -- this is the exact backward-compatibility
    guarantee the pre-existing non-``.py`` fixtures rely on."""
    matching_link = _link_landing_on("staging.internal", "/project/abc123def")
    await matching_link._verify_landed_path("https://staging.internal/project/abc123def")

    mismatched_link = _link_landing_on("staging.internal", "/some/other/page")
    with pytest.raises(FlowProjectUrlMismatch):
        await mismatched_link._verify_landed_path("https://staging.internal/project/abc123def")
