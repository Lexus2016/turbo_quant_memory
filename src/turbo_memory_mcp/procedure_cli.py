"""The ``procedure`` command: test, run, approve and list procedures of the world model.

Procedures run here, never inside the MCP server: a long or broken script must
not block memory, and the agent's client applies its own permission prompt to
the command.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from .world.command import cli_command
from .world.schema import (
    DEFAULT_TIMEOUT_S,
    DEGRADED,
    DRAFT,
    EFFECTS_EXTERNAL,
    EXIT_SERVICE_UNAVAILABLE,
    KIND_PROCEDURE,
    MAX_STREAM_BYTES,
    RETIRED,
    RUN_FAILED,
    RUN_OK,
    RUN_UNAVAILABLE,
    VERIFIED,
    WorldError,
    schema_error,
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


def _stopped(signum: int, _: Any) -> None:
    signal.signal(signum, signal.SIG_IGN)
    raise SystemExit(128 + signum)


def _guarded(action: Any, args: argparse.Namespace) -> int:
    if threading.current_thread() is threading.main_thread():
        # A client that gives up on this command ends it with a signal. Leaving through an exception
        # lets the runner end the procedure and remove its folder; the default action would orphan both.
        for name in ("SIGTERM", "SIGHUP"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), _stopped)
    try:
        return int(action(args))
    except Refused as exc:
        _print({"status": "refused", "message": str(exc)})
    except WorldError as exc:
        _print({"status": "refused", **exc.payload()})
    return EXIT_REFUSED


def _json_bytes(value: Any) -> bytes:
    """Readable JSON; with escapes when the text holds half of a character pair, which UTF-8 cannot carry."""

    try:
        return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    except UnicodeEncodeError:
        return (json.dumps(value, indent=2) + "\n").encode("ascii")


def _print(payload: Any) -> None:
    """Indented for a person at a terminal, on one line for an agent, which pays for every space."""

    indent = 2 if sys.stdout.isatty() else None
    try:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=indent) + "\n")
    except UnicodeEncodeError:  # a console without UTF-8
        sys.stdout.write(json.dumps(payload, indent=indent) + "\n")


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
        except (MasterKeyUnavailable, VaultDecryptError, OSError, ValueError) as exc:
            raise Refused(str(exc)) from None
        if value is None:
            raise Refused(f"secret {name!r} is not in the vault; store it with `turbo-memory-mcp secret-set {name}`")
        AuditLog(vault.secrets_dir).record("get", name)
        values[name] = value
    return values


def _check_startable(procedure: Mapping[str, Any]) -> None:
    from .world.procedures import is_intact

    content = procedure["content"]
    if not is_intact(content, procedure["code"], procedure["tests"]):
        raise Refused(
            f"the code or tests of {procedure['key']} changed since it was tested; run `{cli_command()} procedure test {procedure['key']}`"
        )
    if not procedure["approved"]:
        raise Refused(
            f"{procedure['key']} has external effects and version {procedure['version']} is not approved; "
            f"the owner must run `{cli_command()} procedure approve {procedure['key']}` in a terminal"
        )


def _attempt(
    world: Any, procedure: Mapping[str, Any], given: Any, *, case: Mapping[str, Any] | None = None
) -> tuple[str, str, Any, Any]:
    """One execution with every check around it: (result, detail, output, outcome). Raises Refused if not started.

    ``case`` is the test that this execution belongs to. The output that is returned is masked.
    """

    from .world import runner
    from .world.secret_guard import mask, masked_answer, masker_for, secret_parts, vault_values

    content = procedure["content"]
    problem = schema_error(content["input_schema"], given)
    if problem is not None:
        raise Refused(f"the input does not fit input_schema: {problem}")
    problem = _unmet(content["preconditions"], given=given)
    if problem is not None:
        raise Refused(f"a precondition does not hold: {problem}")
    secrets = _secrets(world, content["secrets"])
    known = [part for value in secrets.values() for part in secret_parts(value, declared=True)]
    known.extend(part for parts in vault_values(world).values() for part in parts)
    outcome = runner.execute(
        procedure["code"], content["code_sha256"], given, timeout_s=content.get("timeout_s", DEFAULT_TIMEOUT_S),
        secrets=secrets, also_masked=known,
    )
    if outcome.unavailable:
        return RUN_UNAVAILABLE, outcome.failure or "", None, outcome
    if outcome.failure is not None:
        return RUN_FAILED, outcome.failure, None, outcome
    if outcome.stdout_truncated:
        return RUN_FAILED, f"the output is larger than {MAX_STREAM_BYTES // 1024} KB", None, outcome
    values = [*secrets.values(), *known]
    try:
        decoded, output = masked_answer(outcome.raw_stdout, values)
    except (ValueError, RecursionError):
        return RUN_FAILED, f"stdout is not one JSON value: {outcome.stdout[:200]!r}", None, outcome
    if output != decoded:
        outcome = replace(outcome, stdout=json.dumps(output, ensure_ascii=False))
    # The checks see what the program really answered: hiding a secret must not look like a mistake of the procedure.
    problem = schema_error(content["output_schema"], decoded)
    if problem is not None:
        if output != decoded:
            problem = "details are hidden, because the output holds a secret"
        return RUN_FAILED, f"the output does not fit output_schema: {mask(problem, values)}", output, outcome
    problem = _unmet(content["postconditions"], given=given, produced=decoded)
    if problem is not None:
        return RUN_FAILED, f"a postcondition does not hold: {problem}", output, outcome
    if case is not None:
        expected = case["expected_output"]
        if not _same_json(output, expected) and not _as_expected(decoded, expected, masker_for(decoded, values)):
            shown = masked_answer(json.dumps(expected), values)[1]
            return RUN_FAILED, f"expected {_short_json(shown)}, got {_short_json(output)}", output, outcome
    return RUN_OK, "", output, outcome


def _as_expected(answer: Any, expected: Any, hidden: Callable[[Any], Any]) -> bool:
    """Whether the real answer is the expected one, where a test may name a secret value as it is or masked.

    Two masked texts are never compared: they could hide two different secrets.
    """

    if isinstance(answer, Mapping) and isinstance(expected, Mapping):
        named = {
            name if name in expected else next((key for key in expected if _as_expected(name, key, hidden)), name): item
            for name, item in answer.items()
        }
        return len(named) == len(answer) and named.keys() == expected.keys() and all(
            _as_expected(item, expected[name], hidden) for name, item in named.items()
        )
    if isinstance(answer, list) and isinstance(expected, list):
        return len(answer) == len(expected) and all(
            _as_expected(item, wanted, hidden) for item, wanted in zip(answer, expected, strict=True)
        )
    if _same_json(answer, expected) or _same_json(hidden(answer), expected):
        return True
    return isinstance(answer, str) and isinstance(expected, str) and _fills_masks(answer, expected, hidden)


_MOST_TRIES = 50


def _fills_masks(answer: str, expected: str, hidden: Callable[[Any], Any]) -> bool:
    """Whether ``answer`` is ``expected`` with a whole secret in the place of every mask."""

    from .world.secret_guard import MASK

    first, *rest = expected.split(MASK)
    if not rest or not answer.startswith(first):
        return False
    cursor = len(first)
    for text in rest[:-1]:
        # The text after a mask may also occur in the secret itself, so look on until the gap is a whole secret.
        end = answer.find(text, cursor + 1)
        for _ in range(_MOST_TRIES):
            if end < 0 or hidden(answer[cursor:end]) == MASK:
                break
            end = answer.find(text, end + 1)
        if end < 0 or hidden(answer[cursor:end]) != MASK:
            return False
        cursor = end + len(text)
    end = len(answer) - len(rest[-1])
    return end > cursor and answer.endswith(rest[-1]) and hidden(answer[cursor:end]) == MASK


def _short_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)[:600]


def _record(procedure: Mapping[str, Any], *, is_test: bool, result: str, detail: str, outcome: Any) -> dict[str, Any]:
    """Store the result. The procedure has already acted, so a failure to store is reported, never raised."""

    try:
        return _change(
            "world_procedure_record", id=procedure["id"], basis=procedure["basis"], is_test=is_test, result=result,
            detail=detail.encode("utf-8", errors="replace").decode("utf-8"), duration_ms=outcome.duration_ms, stdout=outcome.stdout, stderr=outcome.stderr,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        return {"recorded": False, "status": procedure["status"], "reason": str(exc)}


def _unrecorded(recorded: Mapping[str, Any]) -> dict[str, Any]:
    return {} if recorded["recorded"] else {"not_recorded": recorded["reason"]}


def _same_json(left: Any, right: Any) -> bool:
    """JSON equality. In Python True == 1; in JSON they differ."""

    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        return left.keys() == right.keys() and all(_same_json(value, right[name]) for name, value in left.items())
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(map(_same_json, left, right))
    return bool(left == right)


def _visible(text: str, *, keep: str = "") -> str:
    """Text safe for a terminal: control, invisible and direction characters are shown as escapes."""

    return "".join(
        char if char in keep or char.isprintable()
        else char.encode("unicode_escape").decode("ascii")
        for char in text
    )


# ----- actions -----


def _test(args: argparse.Namespace) -> int:
    from .world import procedures

    world = _world()
    _change("world_procedure_adopt", id=args.id)
    procedure = procedures.load(world, args.id)
    _check_startable(procedure)
    report = _run_tests(world, procedure)
    _print(report)
    if report["status"] == RUN_UNAVAILABLE:
        return EXIT_SERVICE_UNAVAILABLE
    return EXIT_OK if report["procedure_status"] == VERIFIED else EXIT_FAILED


def _run_tests(world: Any, procedure: Mapping[str, Any]) -> dict[str, Any]:
    """Run every test, record the verdict and return the report."""

    rows = []
    worst, reason, last = RUN_OK, "", None
    for case in json.loads(procedure["tests"]):
        result, detail, _, last = _attempt(world, procedure, case["input"], case=case)
        row = {"test": case["name"], "result": result, "duration_ms": last.duration_ms}
        if detail:
            row["detail"] = detail
        rows.append(row)
        if result == RUN_FAILED or (result != RUN_OK and worst == RUN_OK):
            worst, reason = result, f"{case['name']}: {detail}"
    recorded = _record(procedure, is_test=True, result=worst, detail=reason, outcome=last)
    return {
        "status": worst, "procedure": procedure["key"], "version": procedure["version"],
        "procedure_status": recorded["status"], "tests": rows, **_unrecorded(recorded),
    }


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
    except (ValueError, RecursionError) as exc:
        raise Refused(f"the input is not JSON: {exc}") from None


def _run(args: argparse.Namespace) -> int:
    from .world import procedures

    # Read the input first: stdin may keep us waiting, and the checks below must describe the moment of the run.
    given = _read_input(args.input)
    world = _world()
    procedure = procedures.load(world, args.id)
    _check_startable(procedure)
    if procedure["untested"]:
        report = _run_tests(world, procedure)
        if report["procedure_status"] != VERIFIED:
            away = report["status"] == RUN_UNAVAILABLE
            message = (
                "an outside service was unavailable while this new version was tested, so it was not run; try again later"
                if away else "the tests of this new version did not pass, so it was not run"
            )
            _print({**report, "message": message})
            return EXIT_SERVICE_UNAVAILABLE if away else EXIT_REFUSED
    elif procedure["status"] in {DRAFT, DEGRADED}:
        raise Refused(
            f"{procedure['key']} is {procedure['status']}: it failed or a rule it applies changed. Correct it with "
            f"save_procedure, or run `{cli_command()} procedure test {procedure['key']}` if it is right as it is"
        )
    result, detail, output, outcome = _attempt(world, procedure, given)
    recorded = _record(procedure, is_test=False, result=result, detail=detail, outcome=outcome)
    if result == RUN_OK:
        return _deliver(args, output, {"duration_ms": outcome.duration_ms, **_unrecorded(recorded)})
    failure = {
        "status": result, "message": detail, "procedure_status": recorded["status"], "stderr": outcome.stderr[-2000:],
        **_unrecorded(recorded),
    }
    if args.output_only:
        print(json.dumps(failure, ensure_ascii=True), file=sys.stderr)
    else:
        _print(failure)
    return EXIT_SERVICE_UNAVAILABLE if result == RUN_UNAVAILABLE else EXIT_FAILED


def _write_whole(path: Path, data: bytes) -> None:
    """Replace a file at once, so that a full disk cannot leave it empty."""

    target = path.resolve()
    if path.is_relative_to("/dev") or (target.exists() and not target.is_file()):
        path.write_bytes(data)  # a device or a pipe; a folder raises
        return
    if target.exists() and not os.access(target, os.W_OK):
        raise PermissionError(f"{path} is read-only")
    if target.exists() and (target.stat().st_nlink > 1 or not os.access(target.parent, os.W_OK)):
        target.write_bytes(data)  # replacing it would break its other names, or is not allowed in this folder
        return
    part = target.with_name(f".{target.name}.{os.getpid()}.part")
    try:
        if target.exists():
            part.touch(mode=0o600)  # nobody may read a private result before its mode is copied
        part.write_bytes(data)
        if target.exists():
            shutil.copymode(target, part)
        os.replace(part, target)
    finally:
        part.unlink(missing_ok=True)


def _deliver(args: argparse.Namespace, output: Any, details: Mapping[str, Any]) -> int:
    """Hand over the output of a run that succeeded; it is printed even when it cannot be saved."""

    problem = None
    if args.output:
        try:
            _write_whole(Path(args.output), _json_bytes(output))
        except (OSError, ValueError) as exc:
            problem = f"the procedure succeeded, but its output cannot be written: {exc}"
    if args.output_only and problem is None:
        _print(output)
    else:
        _print({"status": RUN_OK, "output": output, **details, **({"message": problem} if problem else {})})
    return EXIT_OK if problem is None else EXIT_FAILED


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
    if not procedures.is_intact(content, procedure["code"], procedure["tests"]):
        raise Refused(f"the files of {procedure['key']} were edited; run `{cli_command()} procedure test` on it first")
    # The code is shown from the very bytes whose hash is approved; the file could be swapped meanwhile.
    print(_visible(procedure["code"].decode("utf-8", errors="replace"), keep="\n\t"))
    print("-" * 72)
    print(f"Procedure:  {procedure['key']} (version {procedure['version']}), code above")
    print(f"Goal:       {_visible(content['goal'])}")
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
    _change("world_procedure_approve", id=procedure["id"], version=procedure["version"], shown=procedure["approval_hash"])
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
