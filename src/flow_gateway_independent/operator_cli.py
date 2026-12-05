"""Local client administration; never starts the gateway or performs generation.

Usage counts match enforcement: rolling 24-hour and 30-day reservations.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3
import sys
import time

from .client_registry import ClientRegistry


def nonnegative(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a non-negative integer") from exc
    if number < 0 or number > 2**63 - 1:
        raise argparse.ArgumentTypeError("must be a non-negative 64-bit integer")
    return number


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--registry", required=True, help="client registry JSON path")
    p.add_argument("--ledger", help="existing SQLite idempotency ledger (required for list/show/usage)")
    group = p.add_subparsers(dest="group", required=True)
    client = group.add_parser("client").add_subparsers(dest="command", required=True)
    create = client.add_parser("create", help="create once; default budgets are zero")
    create.add_argument("id")
    create.add_argument("--day", type=nonnegative, default=0)
    create.add_argument("--month", type=nonnegative, default=0)
    client.add_parser("list")
    for name in ("show", "revoke", "enable", "disable", "usage"):
        client.add_parser(name).add_argument("id")
    budget = client.add_parser("budget").add_subparsers(dest="budget_command", required=True)
    set_budget = budget.add_parser("set")
    set_budget.add_argument("id")
    set_budget.add_argument("--day", required=True, type=nonnegative)
    set_budget.add_argument("--month", required=True, type=nonnegative)
    return p


def usage(ledger: str, client_id: str) -> dict:
    # mode=ro prevents an operator typo from creating a new empty ledger.
    uri = Path(ledger).absolute().as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as db:
        now = time.time()
        day, month = db.execute(
            "SELECT COUNT(*) FILTER (WHERE claimed_at > ?), COUNT(*) "
            "FROM budget_usage WHERE client_id = ? AND claimed_at > ?",
            (now - 86400, client_id, now - 30 * 86400),
        ).fetchone()
    return {"day": day, "month": month}


def detail(record: dict, ledger: str, *, usage_only: bool = False) -> dict:
    result = {"id": record["id"], "day_limit": record["day_limit"],
              "month_limit": record["month_limit"], "usage": usage(ledger, record["id"])}
    if not usage_only:
        result.update(prefix=record.get("prefix"), enabled=record["enabled"],
                      revoked=record["revoked"], allowed_tools=record["allowed_tools"])
    return result


def main(argv: list[str] | None = None) -> int:
    p = parser()
    args = p.parse_args(argv)
    if args.command in ("list", "show", "usage") and not args.ledger:
        p.error("--ledger is required for list, show, and usage")
    registry = ClientRegistry(args.registry)
    try:
        if args.command == "create":
            token = registry.create(args.id, day_limit=args.day, month_limit=args.month)
            if token is None:
                raise ValueError("client already exists; token was not rotated")
            print(f"Token: {token}")
            print("Warning: save this token now; it cannot be recovered.", file=sys.stderr)
        elif args.command in ("list", "show", "usage"):
            records = registry.list_clients()
            if args.command == "list":
                output = [detail(r, args.ledger) for r in records]
            else:
                record = next((r for r in records if r["id"] == args.id), None)
                if record is None:
                    raise KeyError(args.id)
                output = detail(record, args.ledger, usage_only=args.command == "usage")
            print(json.dumps(output, sort_keys=True))
        else:
            if args.command == "budget":
                registry.update(args.id, day_limit=args.day, month_limit=args.month)
            elif args.command == "revoke":
                registry.update(args.id, revoked=True)
            else:
                registry.update(args.id, enabled=args.command == "enable")
            print("OK")
    except KeyError:
        print("error: client not found", file=sys.stderr)
        return 1
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
