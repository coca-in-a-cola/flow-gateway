"""Multi-OS-process idempotency test: real parallel processes, not just coroutines.

The owner's brief explicitly calls for checking "конфликтующих ... и
параллельных процессов" (parallel *processes*). An in-process
asyncio/threading test only proves the in-process lock works; it says
nothing about two separate ``flow-gateway-independent`` server
processes sharing the same durable store file, which is the actual
production topology this gateway is meant to run safely under.
"""

from __future__ import annotations

import multiprocessing
from pathlib import Path

from flow_gateway_independent.billing import BillingGateway, SyntheticBillingBackend
from flow_gateway_independent.idempotency import (
    IdempotencyConflictError,
    IdempotencyInProgressError,
    IdempotencyStore,
)


def _worker(db_path: str, ledger_path: str, idempotency_key: str, payload: dict, outcome_queue) -> None:
    """Runs in its own OS process: open a fresh store+backend, submit, report what happened."""
    store = IdempotencyStore(db_path)
    backend = SyntheticBillingBackend(ledger_path=Path(ledger_path))
    gateway = BillingGateway(store, backend)
    try:
        result = gateway.submit(idempotency_key, payload)
        outcome_queue.put(("ok", result))
    except IdempotencyInProgressError:
        outcome_queue.put(("in_progress", None))
    except IdempotencyConflictError:
        outcome_queue.put(("conflict", None))
    finally:
        store.close()


def test_concurrent_processes_sharing_the_store_charge_at_most_once(tmp_path: Path) -> None:
    db_path = tmp_path / "idem.sqlite3"
    ledger_path = tmp_path / "vendor-ledger.tsv"
    idempotency_key = "key-cross-process"
    payload = {"units": 7}

    ctx = multiprocessing.get_context("fork")
    outcome_queue = ctx.Queue()
    processes = [
        ctx.Process(
            target=_worker,
            args=(str(db_path), str(ledger_path), idempotency_key, payload, outcome_queue),
        )
        for _ in range(8)
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=30)
        assert process.exitcode == 0, f"worker process crashed with exitcode {process.exitcode}"

    outcomes = [outcome_queue.get(timeout=5) for _ in processes]
    succeeded = [o for o in outcomes if o[0] == "ok" and o[1]["idempotent_replay"] is False]
    replayed = [o for o in outcomes if o[0] == "ok" and o[1]["idempotent_replay"] is True]
    in_progress = [o for o in outcomes if o[0] == "in_progress"]

    # Exactly one process actually executed the paid action; every other
    # process either got the cached terminal result or was told another
    # claim was already in flight -- never a second real execution.
    assert len(succeeded) == 1, outcomes
    assert len(succeeded) + len(replayed) + len(in_progress) == len(processes)

    # The durable, cross-process ground truth: the external vendor
    # ledger has exactly one line for this key, no matter how many of
    # the 8 processes raced it.
    ledger_lines = ledger_path.read_text(encoding="utf-8").splitlines()
    assert len(ledger_lines) == 1, ledger_lines
    assert ledger_lines[0].startswith(idempotency_key + "\t")


def test_concurrent_processes_with_conflicting_payloads_never_both_execute(tmp_path: Path) -> None:
    db_path = tmp_path / "idem.sqlite3"
    ledger_path = tmp_path / "vendor-ledger.tsv"
    idempotency_key = "key-cross-process-conflict"

    ctx = multiprocessing.get_context("fork")
    outcome_queue = ctx.Queue()
    processes = [
        ctx.Process(
            target=_worker,
            args=(str(db_path), str(ledger_path), idempotency_key, {"units": i}, outcome_queue),
        )
        for i in range(6)
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=30)
        assert process.exitcode == 0

    outcomes = [outcome_queue.get(timeout=5) for _ in processes]
    succeeded = [o for o in outcomes if o[0] == "ok" and o[1]["idempotent_replay"] is False]
    # At most one distinct payload ever actually executes under this key,
    # regardless of how many differently-payloaded processes raced it.
    assert len(succeeded) <= 1, outcomes
    ledger_lines = ledger_path.read_text(encoding="utf-8").splitlines() if ledger_path.exists() else []
    assert len(ledger_lines) <= 1, ledger_lines
