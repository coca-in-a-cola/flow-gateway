"""Synthetic paid-operation backend + the idempotency-gated billing gateway.

This module NEVER calls, mocks the response shape of, or pretends to
perform any real paid upstream action -- there is no real Flow
generation call here or anywhere else in this slice.
``SyntheticBillingBackend`` is an explicit, local, in-process test
double standing in for whatever real metered backend a future slice
wires in; swapping it for a real one is the explicit next step that is
out of scope for this slice (see the project README's "Next step"
section).

``BillingGateway`` is the only thing that ever calls the backend. It
uses :class:`flow_gateway_independent.idempotency.IdempotencyStore` to
guarantee that for a given idempotency key the backend is invoked at
most once, ever, and that an ambiguous backend outcome is durably
recorded as UNKNOWN and never retried automatically by this gateway.
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from flow_gateway_independent.idempotency import (
    CachedOutcome,
    IdempotencyStore,
)

BackendOutcomePolicy = Callable[[str, dict[str, Any]], str]


class PaidBackend(Protocol):
    """Anything ``BillingGateway`` can drive: one method, same shape as
    ``SyntheticBillingBackend.execute`` and now also
    ``flow_gateway_independent.flow_driver.FlowBrowserBackend.execute``.
    """

    def execute(self, idempotency_key: str, payload: dict[str, Any]) -> dict[str, Any]: ...


class AmbiguousBackendOutcomeError(RuntimeError):
    """The synthetic backend's result for this submission is genuinely unknown.

    Models a real-world ambiguous paid submission: the request may or
    may not have reached/charged the backend before the connection was
    lost, so neither "succeeded" nor "failed" would be an honest answer.
    """


@dataclass
class SyntheticBillingBackend:
    """A synthetic stand-in for a real paid backend.

    Maintains an in-memory charge ledger (``charge_count``) completely
    separate from the gateway's own idempotency bookkeeping, so tests can
    assert how many times the paid side effect *actually* ran regardless
    of how many times a client called the gateway tool.

    ``outcome_policy(idempotency_key, payload) -> "succeed" | "fail" | "ambiguous"``
    is an injectable test hook controlling what the synthetic backend
    does on the *next* call for a given key; it defaults to always
    succeeding.
    """

    outcome_policy: BackendOutcomePolicy | None = None
    charge_count: int = 0
    #: Optional path to an append-only, durable "external vendor ledger"
    #: file. Separate from the gateway's own idempotency store on
    #: purpose, so a multi-*process* test can prove at most one real
    #: charge landed, independent of each process's own in-memory
    #: ``charge_count`` (which only ever counts that one process's view).
    ledger_path: Path | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def execute(self, idempotency_key: str, payload: dict[str, Any]) -> dict[str, Any]:
        outcome = "succeed" if self.outcome_policy is None else self.outcome_policy(idempotency_key, payload)

        if outcome == "ambiguous":
            # Deliberately does not touch charge_count/ledger in either
            # direction: a genuinely ambiguous outcome means this test
            # double does not know either, by design.
            raise AmbiguousBackendOutcomeError(
                f"synthetic backend lost the connection before a definite result for {idempotency_key!r}"
            )
        if outcome == "fail":
            return {"status": "failed", "reason": "synthetic_backend_declined"}
        if outcome != "succeed":
            raise ValueError(f"unknown synthetic outcome policy result: {outcome!r}")

        with self._lock:
            self.charge_count += 1
            charge_id = f"synthetic-charge-{self.charge_count}"
        if self.ledger_path is not None:
            # A single small os.write with O_APPEND is atomic across
            # processes on a local filesystem (writes <= PIPE_BUF), which
            # is exactly the property this ledger needs for the
            # multi-process test to be trustworthy.
            line = f"{idempotency_key}\t{charge_id}\n".encode("utf-8")
            fd = os.open(str(self.ledger_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, line)
            finally:
                os.close(fd)
        return {"status": "succeeded", "charge_id": charge_id}


@dataclass(frozen=True)
class SubmissionResult:
    """What ``BillingGateway.submit`` returns on a non-exceptional path."""

    idempotent_replay: bool
    status: str  # "succeeded" or "failed"
    result: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            "idempotent_replay": self.idempotent_replay,
            "status": self.status,
            "result": self.result,
        }


class BillingGateway:
    """Ties a durable :class:`IdempotencyStore` to a paid backend.

    This is the single call path allowed to invoke the backend's
    ``execute``. Every other caller either gets a replayed terminal
    result or an explicit refusal (conflict / in-progress / durable
    unknown) -- see ``idempotency.py`` for the exact exceptions raised.
    """

    def __init__(self, store: IdempotencyStore, backend: PaidBackend) -> None:
        self._store = store
        self._backend = backend

    def submit(self, idempotency_key: str, payload: dict[str, Any], *, budget: dict | None = None) -> dict[str, Any]:
        """Submit a metered operation exactly once per idempotency key.

        Raises (never silently swallowed, never retried internally):
            IdempotencyConflictError: same key, different payload.
            IdempotencyInProgressError: a concurrent claim is executing.
            IdempotencyUnknownOutcomeError: a prior ambiguous submission
                under this key durably blocks automatic retry.
            AmbiguousBackendOutcomeError: *this* call's own backend
                invocation came back ambiguous; the key is now durably
                UNKNOWN for every future caller.
        """
        claim_or_cached = self._store.claim_or_get(idempotency_key, payload, budget=budget)
        if isinstance(claim_or_cached, CachedOutcome):
            return SubmissionResult(
                idempotent_replay=True,
                status=claim_or_cached.status.lower(),
                result=claim_or_cached.result,
            ).as_dict()

        # We hold the claim: we are the only caller allowed to invoke the
        # backend for this key, and we must record exactly one terminal
        # or UNKNOWN outcome no matter how the call below ends.
        try:
            backend_result = self._backend.execute(idempotency_key, payload)
        except BaseException:
            # Any exception escaping the backend call -- the explicit
            # AmbiguousBackendOutcomeError, or any other unexpected
            # failure -- leaves the real-world outcome genuinely unknown
            # from the gateway's point of view: it cannot tell whether
            # the paid side effect happened. The only honest record is
            # UNKNOWN, and this gateway never retries it automatically.
            self._store.record_unknown(idempotency_key)
            raise

        if backend_result["status"] == "succeeded":
            self._store.record_succeeded(idempotency_key, backend_result)
        else:
            self._store.record_failed(idempotency_key, backend_result)

        return SubmissionResult(
            idempotent_replay=False,
            status=backend_result["status"],
            result=backend_result,
        ).as_dict()
