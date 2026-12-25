"""Command line for the person who approves: ``python -m src.approve list``."""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Callable, Mapping

from .approvals import ApprovalError, ApprovalRequest, ApprovalStore
from .audit import AuditLog


def _describe(request: ApprovalRequest) -> str:
    # json.dumps escapes control and non-ASCII characters, so a message cannot repaint the screen.
    return (
        f"request: {request.id}\n"
        f"action:  {request.action}\n"
        f"status:  {request.status}\n"
        f"payload: {json.dumps(request.payload)}"
    )


def main(
    argv: list[str] | None = None,
    env: Mapping[str, str] | None = None,
    ask: Callable[[str], str] = input,
) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.approve", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="show requests waiting for a decision")
    for name in ("show", "approve", "reject"):
        commands.add_parser(name).add_argument("request_id")
    args = parser.parse_args(argv)

    store = ApprovalStore.from_env(os.environ if env is None else env)
    if store is None:
        print("Approvals unavailable: set GATEWAY_STATE_DIR and GATEWAY_APPROVAL_KEY.")
        return 2
    if args.command == "list":
        waiting = store.pending()
        print("\n\n".join(map(_describe, waiting)) if waiting else "Nothing is waiting.")
        return 0

    try:
        request = store.get(args.request_id)
        print(_describe(request))
        if args.command == "show":
            return 0
        approve = args.command == "approve"
        if approve and ask("Type yes to approve this exact action: ").strip() != "yes":
            print("Not approved.")
            return 1
        store.decide(request.id, approve=approve, seen=request)
    except ApprovalError as exc:
        print(exc)
        return 1
    outcome = "approved" if approve else "rejected"
    AuditLog(store.audit_path).record(request.action, outcome, f"request {request.id}")
    print(f"Request {outcome}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
