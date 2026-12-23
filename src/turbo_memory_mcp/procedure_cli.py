"""The ``procedure`` command: test, run, approve and list procedures of the world model.

Procedures run here, never inside the MCP server: a long or broken script must
not block memory, and the agent's client applies its own permission prompt to
the command.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .world.schema import (
    DEFAULT_TIMEOUT_S,
    DEGRADED,
    DRAFT,
    EFFECTS_EXTERNAL,
    EXIT_SERVICE_UNAVAILABLE,
    KIND_PROCEDURE,
    RETIRED,
    WorldError,
)

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_REFUSED = 2


class Refused(Exception):
    """The procedure was not started, or it was and its request is at fault. Never counted as its failure."""


def add_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser(
        "procedure",
        help="Test, run, approve and list the procedures of the world model.",
        description=(
            "Test, run, approve and list the procedures of the world model. A procedure runs with your rights: "
            "'verified' means that its tests passed, not that it is safe."
        ),
    )
    actions = parser.add_subparsers(dest="procedure_command", metavar="action", required=True)

    test = actions.add_parser("test", help="Run the tests of a procedure; passing makes it verified.")
    test.add_argument("id", help="Procedure key or id.")
    test.set_defaults(handler=lambda args: _guarded(_test, args))

    run = actions.add_parser(
        "run", help="Run a verified procedure and print its result as JSON.",
        description=(
            "Run a verified procedure. Exit code: 0 done, 1 the procedure failed, 2 it was not run, "
            f"{EXIT_SERVICE_UNAVAILABLE} an outside service is unavailable."
        ),
    )
    run.add_argument("id", help="Procedure key or id.")
    run.add_argument("--input", default="-", help="JSON file, inline JSON starting with { or [, or - for stdin (default).")
    run.add_argument("--output-only", action="store_true", help="Print only the procedure's own output.")
    run.add_argument("--output", metavar="FILE", help="Write the procedure's own output to FILE when it succeeds.")
    run.set_defaults(handler=lambda args: _guarded(_run, args))

    approve = actions.add_parser(
        "approve", help="Approve one version of a procedure with external effects (owner, interactive terminal)."
    )
    approve.add_argument("id", help="Procedure key or id.")
    approve.set_defaults(handler=lambda args: _guarded(_approve, args))

    listing = actions.add_parser("list", help="List procedures with their status and run counts.")
    listing.set_defaults(handler=lambda args: _guarded(_list, args))


def _guarded(action: Any, args: argparse.Namespace) -> int:
    try:
        return int(action(args))
    except Refused as exc:
        _print({"status": "refused", "message": str(exc)})
    except WorldError as exc:
        _print({"status": "refused", **exc.payload()})
    return EXIT_REFUSED


def _print(payload: Any) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    try:
        sys.stdout.write(text)
    except UnicodeEncodeError:  # a console without UTF-8
        sys.stdout.write(json.dumps(payload, indent=2) + "\n")


def _world() -> Any:
    from .dispatch_common import build_runtime_context
    from .world.store import WorldStore

    _, memory = build_runtime_context()
    return WorldStore(memory)


def _change(tool: str, **kwargs: Any) -> dict[str, Any]:
    """Apply a change through the running daemon, or directly when there is none.

    Either way the write takes the project's file lock, so the direct path is
    safe next to a daemon too old to know the tool.
    """

    from .daemon import DaemonClient, PrimaryUnreachable, maybe_existing_endpoint
    from .dispatcher import make_local_dispatcher, make_proxy_dispatcher

    endpoint = maybe_existing_endpoint()
    if endpoint is not None:
        client = DaemonClient(endpoint)
        try:
            return _checked(make_proxy_dispatcher(client)(tool, kwargs))
        except PrimaryUnreachable:
            pass
        except WorldError:
            raise
        except ValueError as exc:
            if str(exc) != f"Unknown tool: {tool}":
                raise
        finally:
            client.close()
    return _checked(make_local_dispatcher()(tool, kwargs))


def _checked(answer: Mapping[str, Any]) -> dict[str, Any]:
    if answer["status"] == "error":
        details = {name: value for name, value in answer.items() if name not in {"status", "code", "message", "hint"}}
        raise WorldError(answer["code"], answer["message"], answer["hint"], **details)
    return dict(answer)


# ----- checks around a run -----


def _schema_error(schema: Mapping[str, Any], value: Any) -> str | None:
    from jsonschema import Draft202012Validator

    error = next(iter(Draft202012Validator(dict(schema)).iter_errors(value)), None)
    if error is None:
        return None
    where = "/".join(str(part) for part in error.absolute_path)
    return f"{where + ': ' if where else ''}{error.message}"


def _unmet(conditions: Sequence[Mapping[str, str]], *, given: Any, produced: Any = None) -> str | None:
    """The first condition that does not hold, in words; None when all hold."""

    for condition in conditions:
        name, target = next(iter(condition.items()))
        if name == "program" and shutil.which(target) is None:
            return f"program {target!r} is not on PATH"
        if name == "file" and not Path(target).exists():
            return f"file {target!r} does not exist"
        if name in {"input_file", "output_file"}:
            holder = given if name == "input_file" else produced
            path = holder.get(target) if isinstance(holder, Mapping) else None
            if not isinstance(path, str) or not Path(path).exists():
                return f"{name.replace('_', ' ')} {target!r} does not name an existing file"
    return None


def _secrets(world: Any, names: Sequence[str]) -> dict[str, str]:
    if not names:
        return {}
    from .secrets import AuditLog, MasterKeyUnavailable, SecretsStore, VaultDecryptError

    vault = SecretsStore(world.memory.storage_root, world.memory.project.project_id)
    values = {}
    for name in names:
        try:
            value = vault.get(name)
        except (MasterKeyUnavailable, VaultDecryptError) as exc:
            raise Refused(str(exc)) from None
        if value is None:
            raise Refused(f"secret {name!r} is not in the vault; store it with `turbo-memory-mcp secret-set {name}`")
        AuditLog(vault.secrets_dir).record("get", name)
        values[name] = value
    return values


def _check_startable(procedure: Mapping[str, Any]) -> None:
    from .world.store import sha256_hex

    content = procedure["content"]
    if sha256_hex(procedure["code"]) != content["code_sha256"]:
        raise Refused(
            f"the code of {procedure['key']} changed since it was tested; run `turbo-memory-mcp procedure test {procedure['key']}`"
        )
    if not procedure["approved"]:
        raise Refused(
            f"{procedure['key']} has external effects and version {procedure['version']} is not approved; "
            f"the owner must run `turbo-memory-mcp procedure approve {procedure['key']}` in a terminal"
        )


def _attempt(world: Any, procedure: Mapping[str, Any], given: Any) -> tuple[str, str, Any, Any]:
    """One execution with every check around it: (result, detail, output, outcome). Raises Refused if not started."""

    from .world import procedures, runner

    content = procedure["content"]
    problem = _schema_error(content["input_schema"], given)
    if problem is not None:
        raise Refused(f"the input does not fit input_schema: {problem}")
    problem = _unmet(content["preconditions"], given=given)
    if problem is not None:
        raise Refused(f"a precondition does not hold: {problem}")
    outcome = runner.execute(
        procedure["code"], content["code_sha256"], given, timeout_s=content.get("timeout_s", DEFAULT_TIMEOUT_S),
        secrets=_secrets(world, content["secrets"]),
    )
    if outcome.unavailable:
        return procedures.RUN_UNAVAILABLE, outcome.failure or "", None, outcome
    if outcome.failure is not None:
        return procedures.RUN_FAILED, outcome.failure, None, outcome
    if outcome.stdout_truncated:
        return procedures.RUN_FAILED, "the output is larger than 64 KB", None, outcome
    try:
        output = json.loads(outcome.stdout)
    except ValueError:
        return procedures.RUN_FAILED, f"stdout is not one JSON value: {outcome.stdout[:200]!r}", None, outcome
    problem = _schema_error(content["output_schema"], output)
    if problem is not None:
        return procedures.RUN_FAILED, f"the output does not fit output_schema: {problem}", output, outcome
    problem = _unmet(content["postconditions"], given=given, produced=output)
    if problem is not None:
        return procedures.RUN_FAILED, f"a postcondition does not hold: {problem}", output, outcome
    return procedures.RUN_OK, "", output, outcome


def _record(procedure: Mapping[str, Any], *, is_test: bool, result: str, detail: str, outcome: Any) -> dict[str, Any]:
    return _change(
        "world_procedure_record", id=procedure["id"], basis=procedure["basis"], is_test=is_test, result=result,
        detail=detail, duration_ms=outcome.duration_ms, stdout=outcome.stdout, stderr=outcome.stderr,
    )


# ----- actions -----


def _test(args: argparse.Namespace) -> int:
    from .world import procedures

    world = _world()
    _change("world_procedure_adopt", id=args.id)
    procedure = procedures.load(world, args.id)
    _check_startable(procedure)
    cases = json.loads(procedure["tests"])
    report = []
    worst, reason, last = procedures.RUN_OK, "", None
    for case in cases:
        result, detail, output, outcome = _attempt(world, procedure, case["input"])
        last = outcome
        if result == procedures.RUN_OK and output != case["expected_output"]:
            result = procedures.RUN_FAILED
            detail = (
                f"expected {json.dumps(case['expected_output'], ensure_ascii=False)[:600]}, "
                f"got {json.dumps(output, ensure_ascii=False)[:600]}"
            )
        row = {"test": case["name"], "result": result, "duration_ms": outcome.duration_ms}
        if detail:
            row["detail"] = detail
        report.append(row)
        if result == procedures.RUN_FAILED or (result != procedures.RUN_OK and worst == procedures.RUN_OK):
            worst, reason = result, f"{case['name']}: {detail}"
    recorded = _record(procedure, is_test=True, result=worst, detail=reason, outcome=last)
    _print(
        {"status": worst, "procedure": procedure["key"], "version": procedure["version"],
         "procedure_status": recorded["status"], "tests": report}
        | ({} if recorded["recorded"] else {"not_recorded": recorded["reason"]})
    )
    if worst == procedures.RUN_UNAVAILABLE:
        return EXIT_SERVICE_UNAVAILABLE
    return EXIT_OK if worst == procedures.RUN_OK and recorded["recorded"] else EXIT_FAILED


def _read_input(argument: str) -> Any:
    try:
        if argument == "-":
            text = sys.stdin.read()
        elif argument.lstrip()[:1] in {"{", "["}:
            text = argument
        else:
            text = Path(argument).read_text(encoding="utf-8")
        return json.loads(text)
    except OSError as exc:
        raise Refused(f"cannot read the input: {exc}") from None
    except ValueError as exc:
        raise Refused(f"the input is not JSON: {exc}") from None


def _write_output(path: Path, output: Any) -> None:
    try:
        path.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        raise Refused(f"the procedure succeeded, but its output cannot be written: {exc}") from None


def _run(args: argparse.Namespace) -> int:
    from .world import procedures

    world = _world()
    procedure = procedures.load(world, args.id)
    _check_startable(procedure)
    if procedure["status"] in {DRAFT, DEGRADED}:
        raise Refused(
            f"{procedure['key']} is {procedure['status']}; run `turbo-memory-mcp procedure test {procedure['key']}` first"
        )
    result, detail, output, outcome = _attempt(world, procedure, _read_input(args.input))
    recorded = _record(procedure, is_test=False, result=result, detail=detail, outcome=outcome)
    if result == procedures.RUN_OK:
        if args.output:
            _write_output(Path(args.output), output)
        _print(output if args.output_only else {"status": "ok", "output": output, "duration_ms": outcome.duration_ms})
        return EXIT_OK
    failure = {"status": result, "message": detail, "procedure_status": recorded["status"], "stderr": outcome.stderr[-2000:]}
    if args.output_only:
        print(json.dumps(failure, ensure_ascii=True), file=sys.stderr)
    else:
        _print(failure)
    return EXIT_SERVICE_UNAVAILABLE if result == procedures.RUN_UNAVAILABLE else EXIT_FAILED


def _approve(args: argparse.Namespace) -> int:
    from .world import procedures

    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise Refused("approval needs an interactive terminal: the owner decides, not a script or an agent")
    world = _world()
    procedure = procedures.load(world, args.id)
    content = procedure["content"]
    if content["effects"] != EFFECTS_EXTERNAL:
        raise Refused(f"{procedure['key']} has effects {content['effects']!r}; only external effects need approval")
    if procedure["approved"]:
        print(f"{procedure['key']} version {procedure['version']} is already approved.")
        return EXIT_OK
    print(f"Procedure:  {procedure['key']} (version {procedure['version']})")
    print(f"Goal:       {content['goal']}")
    print(f"Secrets:    {', '.join(content['secrets']) or 'none'}")
    print(f"Code:       {world.code_path(procedure['id'], procedure['version'])}")
    print(f"SHA-256:    {content['code_sha256']}")
    print("It acts outside this computer: sends, publishes, deletes or pays. Read the code before you approve it.")
    try:
        typed = input(f"Type {procedure['key']} to approve this version: ").strip()
    except (EOFError, KeyboardInterrupt):
        typed = ""
    if typed != procedure["key"]:
        print("Not approved.")
        return EXIT_REFUSED
    _change("world_procedure_approve", id=procedure["id"], version=procedure["version"])
    print("Approved. Any change to the code, tests or manifest needs a new approval.")
    return EXIT_OK


def _list(_: argparse.Namespace) -> int:
    rows = []
    for element_id, entry in _world().read_index().items():
        if entry["kind"] == KIND_PROCEDURE and entry["status"] != RETIRED:
            rows.append(
                {"key": entry["key"], "id": element_id, "version": entry["version"], "status": entry["status"],
                 "approved": entry.get("approval") is not None, "runs": entry["runs"], "last_run": entry.get("last_run")}
            )
    _print({"procedures": sorted(rows, key=lambda row: row["key"])})
    return EXIT_OK


__all__ = ["add_parser"]
