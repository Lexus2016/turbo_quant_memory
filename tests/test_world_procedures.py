"""Procedures: saving, testing, running, approval, secrets, time limits and degradation."""

from __future__ import annotations

import io
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from world_helpers import World, world_fixture  # noqa: F401

from turbo_memory_mcp import mcp_world, procedure_cli
from turbo_memory_mcp.cli import main
from turbo_memory_mcp.world import runner
from turbo_memory_mcp.world.schema import EXIT_SERVICE_UNAVAILABLE, MAX_STREAM_BYTES
from turbo_memory_mcp.world.store import sha256_hex

DOUBLE = "import json, sys\nvalue = json.load(sys.stdin)\nprint(json.dumps({'result': value['n'] * 2}))\n"
CASES = [{"input": {"n": 2}, "expected_output": {"result": 4}}]


def _manifest(**changes: Any) -> dict[str, Any]:
    number = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}
    result = {"type": "object", "properties": {"result": {"type": "integer"}}, "required": ["result"]}
    return {"key": "double", "goal": "double a number", "input_schema": number, "output_schema": result,
            "effects": "none", **changes}


class Shell:
    """The ``procedure`` command run in the test project."""

    def __init__(self, world: World, capsys: pytest.CaptureFixture[str]) -> None:
        self.world = world
        self._capsys = capsys

    def save(self, code: str = DOUBLE, tests: Any = None, **changes: Any) -> dict[str, Any]:
        evidence = changes.pop("evidence", None) or [f"episode:{self.world.reviewed('accepted', outcome='success')}"]
        return self.world(
            "save_procedure", manifest=_manifest(evidence=evidence, **changes), code=code, tests=tests or CASES,
        )

    def __call__(self, *argv: str) -> tuple[int, dict[str, Any]]:
        self._capsys.readouterr()
        code = main(["procedure", *argv])
        return code, json.loads(self._capsys.readouterr().out)

    def status(self, key: str = "double") -> str:
        return self.world("get_world_element", id=key)["element"]["status"]


@pytest.fixture(name="shell")
def shell_fixture(world: World, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> Shell:
    for name, value in world.env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("TQMEMORY_SECRETS_PASSPHRASE", "test-passphrase")
    monkeypatch.chdir(world.root)
    return Shell(world, capsys)


def test_a_procedure_is_a_draft_until_its_tests_pass_then_runs(shell: Shell) -> None:
    saved = shell.save()
    assert (saved["state"], saved["version"], saved["next"]) == ("draft", 1, "turbo-memory-mcp procedure test double")
    code, refused = shell("run", "double", "--input", '{"n": 5}')
    assert code == 2 and "draft" in refused["message"]

    code, tested = shell("test", "double")
    assert (code, tested["status"], tested["procedure_status"]) == (0, "ok", "verified")
    code, ran = shell("run", "double", "--input", '{"n": 5}')
    assert (code, ran["output"]) == (0, {"result": 10})
    code, bare = shell("run", "double", "--input", '{"n": 6}', "--output-only")
    assert bare == {"result": 12}
    code, _ = shell("run", "double", "--input", '{"n": 7}', "--output", "out.json")
    assert code == 0 and json.loads(Path("out.json").read_text(encoding="utf-8")) == {"result": 14}
    assert shell("run", "double", "--input", '{"n": "x"}', "--output", "none.json")[0] == 2 and not Path("none.json").exists()
    assert "cannot be written" in shell("run", "double", "--input", '{"n": 7}', "--output", "no/dir.json")[1]["message"]


def test_input_comes_from_a_file_or_stdin(shell: Shell, monkeypatch: pytest.MonkeyPatch) -> None:
    shell.save()
    shell("test", "double")
    Path("in.json").write_text('{"n": 7}', encoding="utf-8")
    assert shell("run", "double", "--input", "in.json")[1]["output"] == {"result": 14}
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"n": 8}'))
    assert shell("run", "double")[1]["output"] == {"result": 16}


def test_failing_tests_do_not_verify(shell: Shell) -> None:
    shell.save(tests=[{"input": {"n": 2}, "expected_output": {"result": 5}}])
    code, report = shell("test", "double")
    assert code == 1 and "expected" in report["tests"][0]["detail"]
    assert shell.status() == "draft"


def test_one_changed_byte_blocks_the_run_until_a_new_test(shell: Shell) -> None:
    saved = shell.save()
    shell("test", "double")
    path = shell.world.store.code_path(saved["procedure_id"], 1)
    path.write_bytes(path.read_bytes().replace(b"* 2", b"* 3"))

    code, refused = shell("run", "double", "--input", '{"n": 5}')
    assert code == 2 and "changed" in refused["message"]

    code, _ = shell("test", "double")  # the edit became version 2, and its result is wrong
    assert code == 1 and shell.status() == "draft"
    element = shell.world("get_world_element", id="double")["element"]
    assert element["version"] == 2 and "* 3" in element["code"]


def test_saving_needs_evidence_and_an_expected_version(shell: Shell) -> None:
    bare = shell.world("save_procedure", manifest=_manifest(), code=DOUBLE, tests=CASES)
    assert bare["code"] == "missing_evidence"
    shell.save()
    assert shell.save()["code"] == "duplicate_key"
    assert shell.save(expected_version=9)["code"] == "version_conflict"
    assert shell.save(expected_version=1)["version"] == 2


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"goal": ""}, DOUBLE), ({"effects": "magic"}, DOUBLE), ({"timeout_s": 601}, DOUBLE), ({"timeout_s": 0}, DOUBLE),
        ({"input_schema": {"type": "nonsense"}}, DOUBLE), ({"output_schema": {"$ref": "http://x/y"}}, DOUBLE),
        ({"secrets": ["not a name"]}, DOUBLE), ({"code_sha256": "0" * 64}, DOUBLE), ({"extra": 1}, DOUBLE),
        ({"preconditions": [{"program": "x", "file": "y"}]}, DOUBLE),
        ({}, "import requests\n"), ({}, "def broken(:\n"), ({}, ""), ({}, "from . import x\n"),
    ],
)
def test_invalid_procedures_are_refused(shell: Shell, change: dict[str, Any], code: str) -> None:
    answer = shell.save(code=code, **change)
    assert answer["code"] == "invalid_schema" and answer["hint"]
    assert not shell.world.store.exists()


@pytest.mark.parametrize("tests", [[{}], [{"input": 1}], "x", [{"input": 1, "expected_output": 1, "status": "passed"}]])
def test_a_procedure_needs_real_tests(shell: Shell, tests: Any) -> None:
    assert shell.save(tests=tests)["code"] == "invalid_schema"


def test_no_mcp_tool_can_claim_a_passed_test(shell: Shell) -> None:
    import asyncio

    from turbo_memory_mcp.mcp_app import build_server

    names = {tool.name for tool in asyncio.run(
        build_server(lambda *_: {}, world=mcp_world.WorldSession()).list_tools())}
    assert "save_procedure" in names and not any(name.startswith("world_procedure") for name in names)
    shell.save()
    answer = shell.world("update_world_model", episode_ids=[shell.world.reviewed("fine")],
                         ops=[{"op": "confirm", "id": "double"}])
    assert answer["code"] == "invalid_schema" and shell.status() == "draft"


def test_input_output_and_conditions_are_checked(shell: Shell) -> None:
    shell.save(preconditions=[{"program": "no-such-program-xyz"}])
    code, refused = shell("test", "double")
    assert code == 2 and "no-such-program-xyz" in refused["message"]

    shell.save(expected_version=1, preconditions=[{"file": "needed.txt"}, "any text is a note"])
    assert "needed.txt" in shell("test", "double")[1]["message"]
    Path("needed.txt").touch()
    assert shell("test", "double")[0] == 0
    code, refused = shell("run", "double", "--input", '{"n": "five"}')
    assert code == 2 and "input_schema" in refused["message"]
    assert shell.status() == "verified"  # a wrong request is not the procedure's failure

    shell.save(expected_version=2, code="print('[1]')\n")
    assert "output_schema" in shell("test", "double")[1]["tests"][0]["detail"]
    shell.save(expected_version=3, code="print('not json')\n")
    assert "JSON" in shell("test", "double")[1]["tests"][0]["detail"]
    shell.save(expected_version=4, postconditions=[{"file": "made.txt"}])
    assert "made.txt" in shell("test", "double")[1]["tests"][0]["detail"]


FLAKY = (
    "import json, pathlib, sys\nvalue = json.load(sys.stdin)\nmode = pathlib.Path('mode').read_text()\n"
    "if mode == 'fail': sys.exit('broken')\nif mode == 'away': sys.exit(75)\n"
    "print(json.dumps({'result': value['n'] * 2}))\n"
)


def test_two_failures_in_a_row_degrade_and_an_absent_service_does_not_count(shell: Shell) -> None:
    mode = Path("mode")
    mode.write_text("ok")
    shell.save(code=FLAKY, effects="local")
    shell("test", "double")

    def run() -> tuple[int, dict[str, Any]]:
        return shell("run", "double", "--input", '{"n": 1}')

    mode.write_text("fail")
    code, failed = run()
    assert code == 1 and "broken" in failed["message"] and shell.status() == "verified"
    mode.write_text("away")
    assert run()[0] == EXIT_SERVICE_UNAVAILABLE and shell.status() == "verified"
    mode.write_text("ok")
    run()
    mode.write_text("fail")
    run()
    assert shell.status() == "verified"  # a success in between starts the count again
    run()
    assert shell.status() == "degraded"
    element = shell.world("get_world_element", id="double")["element"]
    assert element["runs"] == {"ok": 2, "failed": 3, "unavailable": 1}

    code, refused = run()
    assert code == 2 and "degraded" in refused["message"]
    assert "double: procedure degraded" in shell.world.session("s2")("start_task", goal="double")["brief"]
    mode.write_text("ok")
    assert shell("test", "double")[0] == 0 and shell.status() == "verified"


def test_a_changed_rule_sends_its_procedure_back_to_draft(shell: Shell) -> None:
    world = shell.world
    world.rule()
    assert shell.save(rule_keys=["unknown"])["code"] == "not_found"
    shell.save(rule_keys=["slot"])
    shell("test", "double")
    answer = world(
        "update_world_model", episode_ids=[world.reviewed("moved")],
        ops=[{"op": "revise", "key": "slot", "expected_version": 1, "content": {"then": "publish at 19:30"}}],
    )
    assert [item["key"] for item in answer["procedures_to_retest"]] == ["double"]
    assert shell.status() == "draft"
    assert shell("run", "double", "--input", '{"n": 1}')[0] == 2
    assert [element["version"] for element in world.store.active_elements() if element["key"] == "slot"] == [2]


def test_a_rule_that_changes_during_a_test_leaves_the_procedure_unverified(
    shell: Shell, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = shell.world
    world.rule()
    shell.save(rule_keys=["slot"])
    real = runner.execute

    def _rule_moves_meanwhile(*args: Any, **kwargs: Any) -> Any:
        outcome = real(*args, **kwargs)
        world("update_world_model", episode_ids=[world.reviewed("moved")],
              ops=[{"op": "revise", "key": "slot", "expected_version": 1, "content": {"then": "x"}}])
        return outcome

    monkeypatch.setattr(runner, "execute", _rule_moves_meanwhile)
    code, report = shell("test", "double")
    assert code == 1 and "changed" in report["not_recorded"] and shell.status() == "draft"


def test_external_effects_need_the_owners_approval_of_each_version(
    shell: Shell, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    shell.save(effects="external")
    code, refused = shell("test", "double")
    assert code == 2 and "approve" in refused["message"]
    code, refused = shell("approve", "double")  # not a terminal
    assert code == 2 and "interactive" in refused["message"]

    for stream in ("stdin", "stdout"):
        monkeypatch.setattr(getattr(sys, stream), "isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda _prompt: "yes")
    assert main(["procedure", "approve", "double"]) == 2
    monkeypatch.setattr("builtins.input", lambda _prompt: "double")
    assert main(["procedure", "approve", "double"]) == 0
    capsys.readouterr()
    assert shell("test", "double")[0] == 0
    assert shell("run", "double", "--input", '{"n": 1}')[0] == 0

    shell.save(effects="external", expected_version=1, goal="double it twice as fast")
    assert shell("test", "double")[0] == 2  # a new version, a new decision


LEAK = (
    "import base64, json, os, sys\njson.load(sys.stdin)\nvalue = os.environ['API_KEY']\n"
    "print(value, base64.b64encode(value.encode()).decode(), file=sys.stderr)\n"
    "print(json.dumps({'result': 1, 'echo': value, 'env': sorted(os.environ)}))\n"
)


def test_a_secret_reaches_the_process_and_nothing_else(shell: Shell, capsys: pytest.CaptureFixture[str]) -> None:
    secret = 'pa"ss\\wörd-1234'
    shell.world("set_secret", name="API_KEY", value=secret)
    shell.save(code=LEAK, secrets=["API_KEY"], output_schema={"type": "object"},
               tests=[{"input": {"n": 1}, "expected_output": {"nope": 1}}])
    code, report = shell("test", "double")
    assert code == 1 and runner.MASK in report["tests"][0]["detail"]

    import base64

    forms = [secret, json.dumps(secret)[1:-1], json.dumps(secret, ensure_ascii=False)[1:-1],
             base64.b64encode(secret.encode()).decode()]
    assert not any(form in json.dumps(report, ensure_ascii=False) for form in forms)
    shell.world("semantic_search", query="double")
    for path in Path(shell.world.env["TQMEMORY_HOME"]).rglob("*"):
        if path.is_file():
            assert not any(form.encode() in path.read_bytes() for form in forms), path
    log = json.loads((shell.world.store.root / "runs" / f"{_id(shell)}.json").read_text(encoding="utf-8"))
    assert log["stderr"].split() == [runner.MASK, runner.MASK]


def _id(shell: Shell) -> str:
    return str(shell.world("get_world_element", id="double")["element"]["id"])


def test_a_missing_secret_stops_the_run_before_it_starts(shell: Shell) -> None:
    shell.save(secrets=["ABSENT"])
    code, refused = shell("test", "double")
    assert code == 2 and "secret-set ABSENT" in refused["message"]


def _execute(code: str, **kwargs: Any) -> runner.Outcome:
    source = code.encode()
    return runner.execute(source, sha256_hex(source), kwargs.pop("payload", {}),
                          **{"timeout_s": 20, "secrets": {}, **kwargs})


def test_the_process_sees_only_path_home_locale_and_its_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LC_ALL", "C.UTF-8")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    monkeypatch.setenv("PYTHONPATH", "/tmp")
    outcome = _execute("import json, os\nprint(json.dumps(sorted(os.environ)))\n", secrets={"TOKEN": "abc"})
    names = {name.upper() for name in json.loads(outcome.stdout)}
    # macOS adds __CF_USER_TEXT_ENCODING to every process by itself.
    allowed = {"PATH", "HOME", "LANG", "LANGUAGE", "TOKEN", "__CF_USER_TEXT_ENCODING",
               "SYSTEMROOT", "PATHEXT", "USERPROFILE", "HOMEDRIVE", "HOMEPATH"}
    assert {"PATH", "TOKEN", "LC_ALL"} <= names
    assert {name for name in names if not name.startswith("LC_")} <= allowed


def test_installed_packages_are_out_of_reach() -> None:
    outcome = _execute("import mcp\n")
    assert outcome.exit_code == 1 and "ModuleNotFoundError" in outcome.stderr


def test_unicode_survives_both_ways() -> None:
    outcome = _execute("import sys\nprint(sys.stdin.read())\n", payload={"назва": "Орина 🎬"})
    assert json.loads(outcome.stdout) == {"назва": "Орина 🎬"}


@pytest.mark.parametrize("secret", ["S3CRET-VALUE-0123456789", "S3CRET-ключ-€uro", "S3CRET\"quoted\\value"])
def test_large_output_is_drained_and_cut_without_splitting_a_secret(secret: str) -> None:
    outcome = _execute(
        "import os, sys\nsys.stdout.write((os.environ['T'] + ' ') * 40000)\nsys.stderr.write('e' * 300000)\n",
        secrets={"T": secret},
    )
    assert outcome.exit_code == 0 and outcome.stdout_truncated
    for text in (outcome.stdout, outcome.stderr):
        assert len(text.encode()) <= MAX_STREAM_BYTES
    assert "S3" not in outcome.stdout


def _is_running(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        code = ctypes.c_ulong()
        ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return code.value == 259
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


# A child, a grandchild, and on POSIX a grandchild that left the process group; all ignore SIGTERM and hold the pipes.
FAMILY = """
import pathlib, subprocess, sys, time
sleeper = (
    "import pathlib, signal, os, sys, time;"
    "hasattr(signal, 'SIGTERM') and signal.signal(signal.SIGTERM, signal.SIG_IGN);"
    "pathlib.Path(sys.argv[1]).write_text(str(os.getpid()));"
)
wait = "time.sleep(120)"
nest = "import subprocess; subprocess.Popen([sys.executable, '-c', {inner!r}, sys.argv[1] + 'b']); time.sleep(120)"
subprocess.Popen([sys.executable, '-c', sleeper + nest.format(inner=sleeper + wait), 'pid-a'])
subprocess.Popen([sys.executable, '-c', sleeper + wait, 'pid-c'], start_new_session=True)
while not all(pathlib.Path(name).exists() and pathlib.Path(name).read_text() for name in ('pid-a', 'pid-ab', 'pid-c')):
    time.sleep(0.05)
"""


@pytest.mark.parametrize(("ending", "timeout"), [("time.sleep(120)", 3.0), ("time.sleep(1.2); print(1)", 20.0)])
def test_nothing_the_procedure_started_outlives_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str, timeout: float
) -> None:
    monkeypatch.chdir(tmp_path)
    began = time.monotonic()
    outcome = _execute(FAMILY + ending + "\n", timeout_s=timeout)
    took = time.monotonic() - began

    assert (outcome.exit_code is None) == (timeout == 3.0)
    if outcome.exit_code is None:
        assert outcome.failure == "timed out after 3 s"
    assert took < 14
    pids = [int(Path(name).read_text()) for name in ("pid-a", "pid-ab", "pid-c")]
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and any(_is_running(pid) for pid in pids):
        time.sleep(0.05)
    assert [pid for pid in pids if _is_running(pid)] == []


def test_search_answers_while_a_procedure_runs(shell: Shell) -> None:
    shell.save(code="import time\ntime.sleep(4)\nprint('{\"result\": 4}')\n")
    done: list[int] = []
    tester = threading.Thread(target=lambda: done.append(main(["procedure", "test", "double"])))
    tester.start()
    time.sleep(1.0)
    for _ in range(3):
        began = time.monotonic()
        assert shell.world("semantic_search", query="double a number")["status"] == "ok"
        assert time.monotonic() - began < 2.0
    assert not done
    tester.join(20)
    assert done == [0]


def test_a_run_is_credited_to_the_task_in_progress(shell: Shell) -> None:
    Path("mode").write_text("ok")
    shell.save(code=FLAKY)
    shell("test", "double")
    episode = shell.world("start_task", goal="double")["episode_id"]
    Path("mode").write_text("fail")
    shell("run", "double", "--input", '{"n": 1}')
    seen = shell.world.store.read_episode(episode)
    assert seen["used_elements"] == [_id(shell)] and seen["observations"][0]["match"] is False
    assert shell.world("world_model_status")["episodes"]["with_procedure_rate"] == 0.5


def test_results_go_through_the_daemon_when_one_runs(shell: Shell, monkeypatch: pytest.MonkeyPatch) -> None:
    from turbo_memory_mcp import daemon
    from turbo_memory_mcp.dispatcher import make_local_dispatcher

    handled: list[str] = []
    local = make_local_dispatcher()

    def handler(tool: str, kwargs: Any) -> Any:
        handled.append(tool)
        return local(tool, kwargs)

    bootstrap = daemon.acquire_daemon_role()
    if bootstrap.role != "primary" or bootstrap.endpoint is None:
        pytest.skip("no daemon transport here")
    listener = daemon.DaemonListener(bootstrap.endpoint, handler)
    try:
        listener.start()
    except PermissionError:
        daemon.release_daemon_lock(bootstrap.endpoint)
        pytest.skip("named pipes are refused on this runner")
    try:
        shell.save()
        assert shell("test", "double")[0] == 0
        assert handled == ["world_procedure_adopt", "world_procedure_record"]
    finally:
        listener.stop()
        daemon.release_daemon_lock(bootstrap.endpoint)


def test_the_list_and_the_brief_show_what_can_run(shell: Shell) -> None:
    shell.save()
    assert "double" not in shell.world.session("s2")("start_task", goal="double a number")["brief"]
    shell("test", "double")
    brief = shell.world.session("s3")("start_task", goal="double a number")["brief"]
    assert "PROCEDURES (tested). Run: turbo-memory-mcp procedure run" in brief
    assert "- double: double a number IN {n:integer} OUT {result:integer}" in brief
    listed = shell("list")[1]["procedures"]
    assert [(row["key"], row["status"]) for row in listed] == [("double", "verified")]


def test_unknown_procedures_and_bad_input_are_refused(shell: Shell) -> None:
    assert shell("run", "nothing")[1]["code"] == "not_found"
    shell.world.rule()
    assert shell("run", "slot")[1]["code"] == "invalid_schema"
    shell.save()
    shell("test", "double")
    assert "JSON" in shell("run", "double", "--input", "{broken")[1]["message"]
    assert "cannot read" in shell("run", "double", "--input", "absent.json")[1]["message"]
    assert procedure_cli.EXIT_REFUSED == 2


def test_the_owner_reviews_rolls_back_and_retires(shell: Shell, capsys: pytest.CaptureFixture[str]) -> None:
    world = shell.world
    world.rule()
    world("update_world_model", episode_ids=[world.reviewed("moved")],
          ops=[{"op": "revise", "key": "slot", "expected_version": 1, "content": {"then": "publish at 19:30"}}])

    def run(*argv: str) -> tuple[int, dict[str, Any]]:
        capsys.readouterr()
        code = main(["world", *argv])
        return code, json.loads(capsys.readouterr().out)

    assert run("list")[1]["elements"][0]["title"] == "slot: publish at 19:30"
    assert run("show", "slot", "--version", "1")[1]["content"]["then"] == "publish at 18:00"
    assert run("rollback", "slot", "--to", "9")[1]["code"] == "not_found"
    code, answer = run("rollback", "slot", "--to", "1")
    assert code == 0 and (answer["applied"][0]["version"], answer["applied"][0]["status"]) == (3, "confirmed")
    assert "publish at 18:00" in world.session("s2")("start_task", goal="publish")["brief"]
    assert run("retire", "slot")[0] == 0
    assert run("list")[1]["elements"] == [] and len(run("list", "--all")[1]["elements"]) == 1
    assert run("status")[1]["elements"] == {"rule": {"retired": 1}}


def test_a_procedure_that_fell_back_to_draft_is_asked_for_again(shell: Shell) -> None:
    world = shell.world
    world.rule()
    done = [world.reviewed("accepted", source="check", outcome="success", task_type="doubling") for _ in range(3)]
    shell.save(rule_keys=["slot"], evidence=[f"episode:{done[0]}"])
    shell("test", "double")
    assert "do_first" not in world.session("s2")("start_task", goal="x", task_type="doubling")
    world("update_world_model", episode_ids=[world.reviewed("moved")],
          ops=[{"op": "revise", "key": "slot", "expected_version": 1, "content": {"then": "x"}}])
    first = world.session("s3")("start_task", goal="x", task_type="doubling")["do_first"]
    assert "double" in first and "expected_version" in first
