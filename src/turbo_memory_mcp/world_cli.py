"""The ``world`` command: the owner's view of what agents learned, with undo."""

from __future__ import annotations

import argparse
import os
from typing import Any

from .procedure_cli import EXIT_OK, Refused, _change, _guarded, _print, _world
from .world.schema import KIND_PROCEDURE, OUTCOME_FAILURE, RETIRED, SOURCE_HUMAN


def add_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser(
        "world",
        help="Review what agents learned in this project; roll back or retire it.",
        description=(
            "Review the world model of the current project and correct it. A rollback or a retirement is your own "
            "verdict: it counts as human evidence. TQMEMORY_LEARNING=off stops automatic learning."
        ),
    )
    actions = parser.add_subparsers(dest="world_command", metavar="action", required=True)

    listing = actions.add_parser("list", help="List elements with their status.")
    listing.add_argument("--all", action="store_true", help="Include retired elements.")
    listing.set_defaults(handler=lambda args: _guarded(_list, args))

    show = actions.add_parser("show", help="Show an element: content, evidence and history.")
    show.add_argument("id", help="Element key or id.")
    show.add_argument("--version", type=int, help="An earlier version.")
    show.set_defaults(handler=lambda args: _guarded(_show, args))

    rollback = actions.add_parser("rollback", help="Bring back an earlier version of a rule or a map node.")
    rollback.add_argument("id", help="Element key or id.")
    rollback.add_argument("--to", type=int, required=True, metavar="VERSION", help="The version to restore.")
    rollback.set_defaults(handler=lambda args: _guarded(_rollback, args))

    retire = actions.add_parser("retire", help="Stop using an element; its history is kept.")
    retire.add_argument("id", help="Element key or id.")
    retire.set_defaults(handler=lambda args: _guarded(_retire, args))

    status = actions.add_parser("status", help="Show metrics and the elements that need attention.")
    status.set_defaults(handler=lambda args: _guarded(_status, args))


def _list(args: argparse.Namespace) -> int:
    rows = [
        {"id": element_id, "kind": entry["kind"], "status": entry["status"], "version": entry["version"],
         "title": entry["title"], "last_confirmed_at": entry["last_confirmed_at"]}
        for element_id, entry in _world().read_index().items() if args.all or entry["status"] != RETIRED
    ]
    _print({"elements": sorted(rows, key=lambda row: (row["kind"], row["title"]))})
    return EXIT_OK


def _show(args: argparse.Namespace) -> int:
    _print(_change("get_world_element", id=args.id, version=args.version, full=True)["element"])
    return EXIT_OK


def _status(_: argparse.Namespace) -> int:
    _print(_change("world_model_status"))
    return EXIT_OK


def _owner_verdict(verdict: str, operation: dict[str, Any]) -> int:
    """Apply one operation on the evidence of a task that records the owner's decision."""

    context = {"session": f"cli-{os.getpid()}", "client": "turbo-memory-mcp world", "learning": False}
    episode_id = _change("start_task", goal=f"Owner's correction: {verdict}", _world=context)["episode_id"]
    _change(
        "finish_task", episode_id=episode_id, outcome=OUTCOME_FAILURE, outcome_source=SOURCE_HUMAN, feedback=verdict,
        _world=context,
    )
    answer = _change("update_world_model", ops=[operation], episode_ids=[episode_id], _world=context)
    _print({"applied": answer["applied"], "procedures_to_retest": answer.get("procedures_to_retest", [])})
    return EXIT_OK


def _current(ref: str) -> tuple[str, dict[str, Any]]:
    """The active element to change. Refused here, before the owner's verdict is written down as a fact."""

    world = _world()
    elements = world.read_index()
    element_id = world.resolve(elements, ref)
    entry = elements[element_id]
    if entry["status"] == RETIRED:
        raise Refused(f"{entry['key']} is already retired")
    return element_id, entry


def _rollback(args: argparse.Namespace) -> int:
    element_id, entry = _current(args.id)
    if entry["kind"] == KIND_PROCEDURE:
        raise Refused(f"{entry['key']} is a procedure: save its older code again with save_procedure, then test it")
    version = int(entry["version"])
    if not 1 <= args.to < version:
        raise Refused(f"{entry['key']} is at version {version}; --to takes an earlier one")
    _world().read_version(element_id, args.to)  # refuse an unknown version before anything is recorded
    return _owner_verdict(
        f"{args.id} is back to version {args.to}",
        {"op": "revise", "id": element_id, "expected_version": version, "restore_version": args.to},
    )


def _retire(args: argparse.Namespace) -> int:
    element_id, _ = _current(args.id)
    return _owner_verdict(f"{args.id} is no longer used", {"op": "retire", "id": element_id})


__all__ = ["add_parser"]
