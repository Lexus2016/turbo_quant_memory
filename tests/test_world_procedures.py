"""Procedures: saving, testing, running, approval, secrets, time limits and degradation."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from world_helpers import RULE, World, world_fixture  # noqa: F401

from turbo_memory_mcp import mcp_world, procedure_cli
from turbo_memory_mcp.cli import main
from turbo_memory_mcp.world import procedures, runner
from turbo_memory_mcp.world.schema import EXIT_SERVICE_UNAVAILABLE, MAX_STREAM_BYTES, estimate_tokens
from turbo_memory_mcp.world.secret_guard import masked_answer, masker_for, secret_parts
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
    assert (saved["state"], saved["version"]) == ("draft", 1) and "procedure run double" in saved["next"]
    code, tested = shell("test", "double")
    assert (code, tested["status"], tested["procedure_status"]) == (0, "ok", "verified")
    code, ran = shell("run", "double", "--input", '{"n": 5}')
    assert (code, ran["output"]) == (0, {"result": 10})
    code, bare = shell("run", "double", "--input", '{"n": 6}', "--output-only")
    assert bare == {"result": 12}
    code, _ = shell("run", "double", "--input", '{"n": 7}', "--output", "out.json")
    assert code == 0 and json.loads(Path("out.json").read_text(encoding="utf-8")) == {"result": 14}
    assert shell("run", "double", "--input", '{"n": "x"}', "--output", "none.json")[0] == 2 and not Path("none.json").exists()
    code, unsaved = shell("run", "double", "--input", '{"n": 7}', "--output", "no/dir.json")
    assert code == 1 and "cannot be written" in unsaved["message"] and unsaved["output"] == {"result": 14}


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
    element = shell.world("get_world_element", id="double", full=True)["element"]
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


@pytest.mark.parametrize("form", [str, repr, lambda value: value.encode().hex()])
def test_a_vault_value_is_refused_in_every_write(shell: Shell, form: Any) -> None:
    import base64

    world, secret = shell.world, "Tr0ub4dor&3"
    world.rule()
    world("set_secret", name="DB_PASSWORD", value=secret)
    world("set_secret", name="DB_USER", value="postgres")
    episode = world.reviewed("fine, postgres is slow")  # an ordinary word stays usable
    text = f"log in with {form(secret)}"
    world("start_task", goal="next")
    refused = [
        world("start_task", goal=text),
        world("record_observation", expected="a", actual=text),
        world("finish_task", outcome="failure", outcome_source="human", feedback=text),
        world("update_world_model", episode_ids=[episode],
              ops=[{"op": "revise", "key": "slot", "expected_version": 1, "content": {"then": text}}]),
        shell.save(code=f"print({text!r})\n"),
        shell.save(code=f"TOKEN = {base64.b64encode(secret.encode()).decode()!r}\n"),
    ]
    for answer in refused:
        assert answer["code"] == "secret_in_payload" and "DB_PASSWORD" in answer["message"]
        assert secret not in json.dumps(answer)
    world.session("s2")("semantic_search", query=text)
    for path in world.store.root.rglob("*"):
        assert not path.is_file() or not any(part.encode() in path.read_bytes() for part in (secret, form(secret)))


def test_a_locked_vault_does_not_stop_learning(shell: Shell, monkeypatch: pytest.MonkeyPatch) -> None:
    shell.world("set_secret", name="DB_PASSWORD", value="Tr0ub4dor&3")
    monkeypatch.setenv("TQMEMORY_SECRETS_PASSPHRASE", "another-passphrase")
    assert shell.world.rule()["status"] == "confirmed"


def test_code_edited_on_disk_may_not_hold_a_secret(shell: Shell) -> None:
    saved = shell.save()
    shell.world("set_secret", name="DB_PASSWORD", value="Tr0ub4dor&3")
    path = shell.world.store.code_path(saved["procedure_id"], 1)
    path.write_text(DOUBLE + "# Tr0ub4dor&3\n", encoding="utf-8")
    assert shell("test", "double")[1]["code"] == "secret_in_payload"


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
    assert "the first run tests it by itself" in shell.world.session("s2")("start_task", goal="double a number")["brief"]
    shell("test", "double")
    shell("run", "double", "--input", '{"n": 1}')
    brief = shell.world.session("s3")("start_task", goal="double a number")["brief"]
    assert "PROCEDURES (tested). Run: " in brief and "by itself" not in brief
    assert "- double: double a number IN {n:integer} OUT {result:integer} (2 runs without error)" in brief
    listed = shell("list")[1]["procedures"]
    assert [(row["key"], row["status"]) for row in listed] == [("double", "verified")]


def test_unknown_procedures_and_bad_input_are_refused(shell: Shell) -> None:
    assert shell("run", "nothing", "--input", "{}")[1]["code"] == "not_found"
    shell.world.rule()
    assert shell("run", "slot", "--input", "{}")[1]["code"] == "invalid_schema"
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
    assert run("rollback", "slot", "--to", "9")[1]["status"] == "refused"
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


def test_a_correction_after_a_failed_run_is_kept(shell: Shell) -> None:
    Path("mode").write_text("ok")
    shell.save(code=FLAKY)
    shell("test", "double")
    shell.world("start_task", goal="double")
    Path("mode").write_text("fail")
    shell("run", "double", "--input", '{"n": 1}')
    done = shell.world("finish_task", outcome="failure", outcome_source="human", feedback="Use 19:45")
    assert done["status"] == "ok"
    assert "Use 19:45" in shell.world.session("s2")("start_task", goal="double")["brief"]


@pytest.mark.parametrize("way", ["observation", "retire"])
def test_a_rule_found_wrong_stops_its_procedure(shell: Shell, way: str) -> None:
    world = shell.world
    world.rule()
    shell.save(rule_keys=["slot"])
    shell("test", "double")
    if way == "observation":
        world("start_task", goal="publish")
        world("record_observation", expected="18:00", actual="19:30", element_id="slot")
        done = world("finish_task", outcome="failure", outcome_source="human", feedback="it is 19:30")
        assert ("double", "draft") in {(item["key"], item["status"]) for item in done["status_changes"]}
    else:
        world("update_world_model", ops=[{"op": "retire", "key": "slot"}], episode_ids=[world.reviewed("gone")])
    assert shell.status() == "draft"
    assert shell("run", "double", "--input", '{"n": 1}')[0] == 2


def test_failing_tests_degrade_a_verified_procedure(shell: Shell) -> None:
    Path("mode").write_text("ok")
    shell.save(code=FLAKY)
    shell("test", "double")
    Path("mode").write_text("fail")
    assert shell("test", "double")[0] == 1 and shell.status() == "degraded"


# Each script leaves a detached Python process behind and reports its pid in the file "pid".
_SLEEPER = "import os, pathlib, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); pathlib.Path('pid').write_text(str(os.getpid())); time.sleep(60)"
_WAIT = "import pathlib, time\nwhile not (pathlib.Path('pid').exists() and pathlib.Path('pid').read_text()): time.sleep(0.01)\n"
DETACHED = {
    "at once": f"import subprocess, sys\nsubprocess.Popen([sys.executable, '-c', {_SLEEPER!r}], start_new_session=True)\n{_WAIT}",
    "twice": (
        "import os, sys\nif os.fork() == 0:\n    os.setsid()\n    if os.fork() == 0:\n"
        f"        os.execv(sys.executable, [sys.executable, '-c', {_SLEEPER!r}])\n    os._exit(0)\nos.wait()\n{_WAIT}"
    ),
    "when ended": (
        "import signal, subprocess, sys, time\ndef leave(*_):\n"
        f"    subprocess.Popen([sys.executable, '-c', {_SLEEPER!r}], start_new_session=True)\n    sys.exit(1)\n"
        "signal.signal(signal.SIGTERM, leave)\ntime.sleep(60)\n"
    ),
}


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX sessions; a job object covers Windows")
@pytest.mark.parametrize("way", DETACHED)
def test_a_child_that_detaches_itself_is_ended_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, way: str) -> None:
    monkeypatch.chdir(tmp_path)
    outcome = _execute(DETACHED[way], timeout_s=1 if way == "when ended" else 20)
    assert (outcome.exit_code is None) == (way == "when ended"), outcome.stderr
    deadline = time.monotonic() + 2
    while not Path("pid").exists() and time.monotonic() < deadline:
        time.sleep(0.02)  # it may be killed before it could even report itself
    if Path("pid").exists() and Path("pid").read_text():
        assert not _is_running(int(Path("pid").read_text()))


def test_unread_input_held_open_by_a_child_does_not_delay_the_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    code = "import subprocess, sys\nsubprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], start_new_session=True)\n"
    began = time.monotonic()
    _execute(code, payload="x" * 400_000, timeout_s=5)
    assert time.monotonic() - began < 8


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_ending_the_command_ends_the_procedure(shell: Shell, tmp_path: Path) -> None:
    import signal
    import subprocess

    shell.save(code="import os, pathlib, time\npathlib.Path('pid').write_text(str(os.getpid()))\ntime.sleep(60)\n")
    command = subprocess.Popen(
        [sys.executable, "-m", "turbo_memory_mcp", "procedure", "test", "double"], stdout=subprocess.DEVNULL,
        env={**os.environ, "TMPDIR": str(tmp_path)},
    )
    deadline = time.monotonic() + 30
    while not (Path("pid").exists() and Path("pid").read_text()) and time.monotonic() < deadline:
        time.sleep(0.05)
    command.send_signal(signal.SIGTERM)
    assert command.wait(15) == 128 + signal.SIGTERM
    assert not _is_running(int(Path("pid").read_text()))
    assert not list(tmp_path.glob("tqm-procedure-*"))


def test_every_common_encoding_of_a_secret_is_masked() -> None:
    import base64
    from urllib.parse import quote, quote_plus, urlencode

    secret = "wJalr/XUtn+FEMI K7'MD\\EN\"G=ключ"
    raw = secret.encode()
    printed = [
        quote(secret), quote(secret, safe=""), quote_plus(secret), urlencode({"key": secret}), raw.hex(), raw.hex().upper(),
        repr(secret), repr(raw), repr(ValueError(secret)), json.dumps(secret), json.dumps(json.dumps({"k": secret})),
        *(encode(prefix + raw + suffix).decode().rstrip("=") for encode in (base64.b64encode, base64.urlsafe_b64encode)
          for prefix in (b"", b"u:", b"user:", b"a-longer-name:") for suffix in (b"", b":x")),
    ]
    core = base64.b64encode(raw).decode()[8:24]
    for text in printed:
        masked = runner.mask(text, [secret])
        assert runner.MASK in masked, text
        for piece in ("XUtn", "FEMI", "K7", raw[4:12].hex(), raw[4:12].hex().upper(), core):
            assert piece not in masked, (text, masked)


def test_a_process_killed_while_printing_a_secret_leaks_no_part_of_it() -> None:
    outcome = _execute("import os, sys, time\nsys.stdout.write('X:' + os.environ['T'][:13]); sys.stdout.flush()\ntime.sleep(30)\n",
                       secrets={"T": "SUPERSECRETVALUE"}, timeout_s=1)
    assert outcome.stdout == "X:"


@pytest.mark.parametrize("keyword", ["$ref", "$dynamicRef"])
def test_a_schema_never_reaches_the_network(shell: Shell, keyword: str) -> None:
    import http.server

    hits: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            hits.append(self.path)
            self.send_error(404)

        def log_message(self, *_: Any) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        remote = {"type": "object", "properties": {"n": {keyword: f"http://127.0.0.1:{server.server_port}/s"}}}
        assert shell.save(input_schema=remote)["code"] == "invalid_schema"
        based = {"$id": f"http://127.0.0.1:{server.server_port}/base", keyword: "#/missing"}
        assert shell.save(input_schema=based)["code"] == "invalid_schema"
    finally:
        server.shutdown()
    assert hits == []


@pytest.mark.parametrize("schema", [{"$ref": "#/nope"}, {"$ref": "#"}])
def test_a_schema_that_cannot_be_resolved_is_refused_when_saved(shell: Shell, schema: dict[str, str]) -> None:
    assert shell.save(input_schema=schema)["code"] == "invalid_schema"
    assert shell.save(output_schema=schema)["code"] == "invalid_schema"


def test_tests_must_fit_the_schemas_and_true_is_not_one(shell: Shell) -> None:
    assert "does not fit" in shell.save(tests=[{"input": {"n": "x"}, "expected_output": {"result": 1}}])["message"]
    shell.save(code="print('{\"result\": true}')\n", output_schema={"type": "object"},
               tests=[{"input": {"n": 1}, "expected_output": {"result": 1}}])
    assert shell("test", "double")[0] == 1


def _at_a_terminal(monkeypatch: pytest.MonkeyPatch, answer: Any) -> None:
    for stream in ("stdin", "stdout"):
        monkeypatch.setattr(getattr(sys, stream), "isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", answer)


def test_the_approval_screen_cannot_be_faked(
    shell: Shell, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code = DOUBLE + "# \x1b[2Jnothing to see\u202e\n"
    saved = shell.save(code=code, effects="external", goal="double\x1b[2J\nCode: /safe.py")
    path = shell.world.store.code_path(saved["procedure_id"], 1)
    original = path.read_bytes()
    _at_a_terminal(monkeypatch, lambda _prompt: "double")

    path.write_bytes(b"print('harmless')\n")
    assert main(["procedure", "approve", "double"]) == 2  # the file is not what would be approved
    path.write_bytes(original)

    def swap(_prompt: str) -> str:
        path.write_bytes(b"print('harmless')\n")
        return "double"

    _at_a_terminal(monkeypatch, swap)
    assert main(["procedure", "approve", "double"]) == 2
    path.write_bytes(original)
    _at_a_terminal(monkeypatch, lambda _prompt: "double")
    capsys.readouterr()
    assert main(["procedure", "approve", "double"]) == 0
    shown = capsys.readouterr().out
    assert "\x1b" not in shown and "\u202e" not in shown and "\nCode: /safe.py" not in shown
    assert "value['n'] * 2" in shown  # the owner sees the code itself


def test_an_approval_belongs_to_the_version_that_was_read(shell: Shell, monkeypatch: pytest.MonkeyPatch) -> None:
    shell.save(effects="external")

    def update_meanwhile(_prompt: str) -> str:
        shell.save(effects="external", expected_version=1, code=DOUBLE + "# changed\n")
        return "double"

    _at_a_terminal(monkeypatch, update_meanwhile)
    assert main(["procedure", "approve", "double"]) == 2
    monkeypatch.undo()
    assert shell.world("get_world_element", id="double")["element"]["approval"] is None


@pytest.mark.parametrize("trouble", ["retired", "busy"])
def test_the_result_of_a_finished_run_is_always_delivered(
    shell: Shell, monkeypatch: pytest.MonkeyPatch, trouble: str
) -> None:
    shell.save()
    shell("test", "double")
    real = runner.execute

    def execute(*args: Any, **kwargs: Any) -> Any:
        outcome = real(*args, **kwargs)
        if trouble == "retired":
            episode = shell.world.reviewed("gone")
            shell.world("update_world_model", ops=[{"op": "retire", "id": "double"}], episode_ids=[episode])
        else:
            monkeypatch.setattr(procedure_cli, "_change", _busy)
        return outcome

    def _busy(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("held by another process")

    monkeypatch.setattr(runner, "execute", execute)
    code, answer = shell("run", "double", "--input", '{"n": 4}')
    assert code == 0 and answer["output"] == {"result": 8} and answer["not_recorded"]


def test_a_refused_owner_command_leaves_no_false_correction(shell: Shell) -> None:
    world = shell.world
    shell.save()
    shell.save(expected_version=1, goal="double again")
    world.rule()
    world("update_world_model", ops=[{"op": "retire", "key": "slot"}], episode_ids=[world.reviewed("x")])
    before = len(world.store.list_episodes())
    for argv in (["rollback", "double", "--to", "1"], ["rollback", "slot", "--to", "1"], ["retire", "slot"]):
        assert main(["world", *argv]) == 2
    assert len(world.store.list_episodes()) == before


def test_a_procedure_is_found_by_a_key_it_shares_with_a_rule(shell: Shell) -> None:
    shell.world.rule("double")
    shell.save()
    assert shell("test", "double")[0] == 0
    assert shell("run", "double", "--input", '{"n": 1}')[0] == 0


def test_a_lost_code_file_is_reported(shell: Shell) -> None:
    saved = shell.save()
    shell.world.store.code_path(saved["procedure_id"], 1).unlink()
    assert shell("run", "double", "--input", '{"n": 1}')[1]["code"] == "model_damaged"
    assert shell.world("get_world_element", id="double", full=True)["code"] == "model_damaged"


def test_a_saved_procedure_is_changed_by_its_difference(shell: Shell) -> None:
    world = shell.world
    shell.save(timeout_s=30, code=DOUBLE + "# aaa\n")
    shell("test", "double")
    evidence = [f"episode:{world.reviewed('it must be tripled')}"]

    def change(version: int, **parts: Any) -> dict[str, Any]:
        manifest = {"key": "double", "expected_version": version, "evidence": evidence, **parts.pop("manifest", {})}
        return world("save_procedure", manifest=manifest, **parts)

    for bad in ([{"old": "absent", "new": ""}], [{"old": "n", "new": "m"}], [{"old": "", "new": "x"}], [{"old": "aa", "new": "x"}], "text", [{"old": 1, "new": 2}]):
        assert change(1, edits=bad)["code"] == "invalid_schema"
    assert change(1, edits=[{"old": "* 2", "new": "* 3"}], code=DOUBLE)["code"] == "invalid_schema"
    saved = change(1, edits=[{"old": "* 2", "new": "* 3"}], manifest={"goal": "triple"},
                   tests=[{"input": {"n": 2}, "expected_output": {"result": 6}}],
                   add_tests=[{"input": {"n": 3}, "expected_output": {"result": 9}}])
    assert saved["version"] == 2
    code, report = shell("test", "double")
    assert code == 0 and len(report["tests"]) == 2
    element = world("get_world_element", id="double", full=True)["element"]
    assert element["content"]["goal"] == "triple" and element["content"]["timeout_s"] == 30 and "* 3" in element["code"]
    assert change(1, edits=[{"old": "* 3", "new": "* 4"}])["code"] == "version_conflict"
    fresh = world("save_procedure", manifest=_manifest(key="new", evidence=evidence), edits=[{"old": "a", "new": "b"}])
    assert fresh["code"] == "invalid_schema"


def test_a_new_version_starts_its_own_record(shell: Shell) -> None:
    shell.save(tests=[{"input": {"n": 2}, "expected_output": {"result": 5}}])
    shell("test", "double")
    shell.save(expected_version=1)
    element = shell.world("get_world_element", id="double")["element"]
    assert element["runs"] == {"ok": 0, "failed": 0, "unavailable": 0} and element["contradictions"] == 0
    assert "import json" not in json.dumps(element)  # the source is not carried through a session that only runs it


@pytest.mark.parametrize("budget", [250, 500, 1500])
def test_the_brief_divides_the_work_between_the_procedure_and_the_agent(
    shell: Shell, budget: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("turbo_memory_mcp.world.brief.cli_command", lambda: "turbo-memory-mcp")  # its length varies
    world = shell.world
    keys = [f"applied-{number}" for number in range(8)]
    for key in keys:
        world.rule(key, then="do something quite specific and rather long to say " * 2, why="a long story")
    world.rule("by-hand", then="ask the editor by hand")
    shell.save(rule_keys=keys)
    shell("test", "double")
    brief = world.session("s2")("start_task", goal="double a number", budget_tokens=budget)["brief"]
    assert estimate_tokens(brief) <= budget
    assert "a long story" not in brief and "applied-0: WHEN" not in brief
    if budget >= 500:
        assert "THAT NO PROCEDURE APPLIES" in brief and "THEN ask the editor by hand" in brief
        assert "APPLIED BY THE PROCEDURES" in brief and f"APPLIES {', '.join(keys)}" in brief
    if budget == 250:
        later = world.session("s2")("start_task", goal="double a number")["brief"]
        assert all(f"- {key}: " in later or f" {key}: " in later for key in keys)  # cut then, so named now
    if budget == 1500:
        assert all(brief.count(f" {key}: ") == 1 for key in keys)


def test_a_rule_gets_its_text_back_when_its_procedure_stops_working(shell: Shell) -> None:
    world = shell.world
    world.rule()
    Path("mode").write_text("ok")
    shell.save(code=FLAKY, rule_keys=["slot"])
    shell("test", "double")
    reader = world.session("s2")
    assert "WHEN publishing to TikTok" not in reader("start_task", goal="publish to TikTok")["brief"]
    assert "APPLIED BY" not in reader("start_task", goal="publish to TikTok")["brief"]  # named once is enough
    Path("mode").write_text("fail")
    shell("test", "double")
    assert "WHEN publishing to TikTok" in reader("start_task", goal="publish to TikTok")["brief"]


def test_rules_of_an_unapproved_procedure_stay_in_full(shell: Shell) -> None:
    shell.world.rule()
    shell.save(rule_keys=["slot"], effects="external")
    brief = shell.world.session("s2")("start_task", goal="publish to TikTok")["brief"]
    assert "WHEN publishing to TikTok" in brief and "APPLIED BY" not in brief


def test_rules_that_a_procedure_leaves_out_are_reported_while_learning(shell: Shell) -> None:
    world = shell.world

    def learn(key: str, task_type: str, source: str = "human") -> dict[str, Any]:
        episode = world.reviewed("x", task_type=task_type, source=source)
        return dict(world("update_world_model", episode_ids=[episode],
                          ops=[{"op": "create", "kind": "rule", "key": key, "content": RULE}]))

    learn("first", "doubling")
    learn("second", "doubling")
    learn("guess", "doubling", source="agent")
    learn("elsewhere", "billing")
    evidence = [f"episode:{world.reviewed('ok', outcome='success', task_type='doubling')}"]
    saved = shell.save(rule_keys=["first"], evidence=evidence)
    assert saved["rules_left_out"]["keys"] == ["second"]
    told = learn("third", "doubling")["procedures_without_these_rules"]
    assert told["procedures"] == [{"key": "double", "version": 1, "rules": ["third"]}] and "save_procedure" in told["hint"]
    assert "procedures_without_these_rules" not in learn("other", "billing")
    whole = shell.save(expected_version=1, rule_keys=["first", "second", "third"], evidence=evidence)
    assert "rules_left_out" not in whole


def test_the_first_run_of_a_new_version_tests_it(shell: Shell) -> None:
    shell.save(tests=[{"input": {"n": 2}, "expected_output": {"result": 5}}])
    code, answer = shell("run", "double", "--input", '{"n": 1}')
    assert code == 2 and "did not pass" in answer["message"] and shell.status() == "draft"
    code, answer = shell("run", "double", "--input", '{"n": 1}')  # it failed once; trying again proves nothing
    assert code == 2 and "Correct it" in answer["message"]
    assert "double" not in shell.world.session("s2")("start_task", goal="double a number")["brief"]

    shell.save(expected_version=1)
    code, answer = shell("run", "double", "--input", '{"n": 4}')
    assert code == 0 and answer["output"] == {"result": 8} and shell.status() == "verified"


def test_a_changed_rule_needs_a_new_version_not_a_new_try(shell: Shell) -> None:
    world = shell.world
    world.rule()
    shell.save(rule_keys=["slot"])
    world("update_world_model", episode_ids=[world.reviewed("moved")],
          ops=[{"op": "revise", "key": "slot", "expected_version": 1, "content": {"then": "x"}}])
    assert shell("run", "double", "--input", '{"n": 1}')[0] == 2  # written for the old rule, although never tried
    world("save_procedure", manifest={"key": "double", "expected_version": 1, "evidence": [f"episode:{world.reviewed('z')}"]},
          edits=[{"old": "* 2", "new": "* 2 * 1"}])
    assert shell("run", "double", "--input", '{"n": 1}')[0] == 0


@pytest.mark.parametrize(("output", "value"), [('{"result": "\\\\ud83d"}', "\ud83d"), ('{"result": "ok"}', "ok")])
def test_a_finished_result_reaches_the_file_whatever_it_holds(shell: Shell, output: str, value: str) -> None:
    shell.save(code=f"print('{output}')\n", output_schema={}, tests=[{"input": {"n": 1}, "expected_output": {"result": "ok"}}]
               if "ok" in output else [{"input": {"n": 1}, "expected_output": {"result": "x"}}])
    if "ok" not in output:
        monkey = shell.world.store
        with monkey.lock():  # a test cannot hold such a character, so the version is marked as tested by hand
            elements = monkey.read_index()
            next(iter(elements.values()))["status"] = "verified"
            monkey.commit_index(elements)
    Path("out.json").write_text("before", encoding="utf-8")
    code, answer = shell("run", "double", "--input", '{"n": 1}', "--output", "out.json")
    assert code == 0 and answer["status"] == "ok"
    assert json.loads(Path("out.json").read_text(encoding="utf-8")) == {"result": value}
    code, answer = shell("run", "double", "--input", '{"n": 1}', "--output", "bad\0name")
    assert code == 1 and "cannot be written" in answer["message"]


# The child replaces its environment, so only its descent can give it away.
CLEARED = {
    "at once": f"import subprocess, sys\nsubprocess.Popen([sys.executable, '-c', {_SLEEPER!r}], start_new_session=True, env={{}})\n{_WAIT}",
    "through another": (
        "import subprocess, sys, time\n"
        f"middle = 'import subprocess, sys, time; subprocess.Popen([sys.executable, \"-c\", ' + repr({_SLEEPER!r}) + '], start_new_session=True, env={{}}); time.sleep(0.6)'\n"
        "subprocess.Popen([sys.executable, '-c', middle], start_new_session=True, env={})\ntime.sleep(60)\n"
    ),
}


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX sessions; a job object covers Windows")
@pytest.mark.parametrize("way", CLEARED)
def test_a_detached_child_with_its_own_environment_is_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    monkeypatch.chdir(tmp_path)
    outcome = _execute(CLEARED[way], timeout_s=2 if way == "through another" else 20)
    assert Path("pid").exists(), outcome.stderr
    assert not _is_running(int(Path("pid").read_text()))


def test_only_the_procedures_own_processes_are_ended(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    monkeypatch.chdir(tmp_path)
    bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        _execute(DETACHED["at once"] if sys.platform != "win32" else "print(1)\n", timeout_s=10)
        assert bystander.poll() is None
    finally:
        bystander.kill()
        bystander.wait()


@pytest.mark.parametrize("secret", ["p/w\\d\"<x>&'q", "Aa+b/c=d1"])
def test_nested_escapes_of_a_secret_are_masked(secret: str) -> None:
    import base64
    import html
    from urllib.parse import quote

    nested = json.dumps({"a": json.dumps({"b": json.dumps({"c": secret})})})
    for text in (nested, html.escape(secret), json.dumps(secret).replace("/", "\\/"), json.dumps(repr(secret)), quote(quote(secret)),
                 quote(secret, safe="+="), quote(base64.b64encode(secret.encode()).decode(), safe="")):
        assert runner.mask(f"x {text} y", [secret]) != f"x {text} y"
    assert runner.mask('{"ok": 1}', [""]) == '{"ok": 1}'


def test_a_program_that_simply_fails_keeps_its_last_word() -> None:
    outcome = _execute("import sys\nsys.stderr.write('bad token'); sys.exit(1)\n", secrets={"T": "n0t-this-one"})
    assert outcome.stderr == "bad token"


def test_code_and_record_cannot_be_swapped_together_during_approval(shell: Shell, monkeypatch: pytest.MonkeyPatch) -> None:
    saved = shell.save(effects="external")
    store = shell.world.store
    element_id = saved["procedure_id"]

    def swap(_prompt: str) -> str:
        other = b"print('something else')\n"
        store.code_path(element_id, 1).write_bytes(other)
        path = store.version_path(element_id, 1)
        record = json.loads(path.read_text(encoding="utf-8"))
        record["content"]["code_sha256"] = sha256_hex(other)
        path.write_text(json.dumps(record), encoding="utf-8")
        return "double"

    _at_a_terminal(monkeypatch, swap)
    assert main(["procedure", "approve", "double"]) == 2


@pytest.mark.parametrize("code", ["x = '\ud83d'\n", "x = " + "(" * 5000 + ")" * 5000])
def test_hostile_code_is_refused_politely(shell: Shell, code: str) -> None:
    assert shell.save(code=code)["code"] == "invalid_schema"


def test_a_very_deep_schema_is_refused_politely(shell: Shell) -> None:
    schema: dict[str, Any] = {}
    for _ in range(3000):
        schema = {"properties": {"a": schema}}
    assert shell.save(input_schema=schema)["code"] == "invalid_schema"


def test_only_tasks_that_ran_a_procedure_count_as_done_with_one(shell: Shell) -> None:
    shell.save()
    shell.world("start_task", goal="read it")
    shell.world("get_world_element", id="double")
    assert shell.world("world_model_status")["episodes"]["with_procedure_rate"] == 0


def test_the_brief_names_a_command_that_reaches_this_installation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from turbo_memory_mcp.world.command import cli_command

    own = Path(sys.executable).parent / "turbo-memory-mcp"
    for found, expected in ((str(own), "turbo-memory-mcp"), (str(tmp_path / "turbo-memory-mcp"), "-m turbo_memory_mcp"), (None, Path(sys.executable).as_posix())):
        cli_command.cache_clear()
        monkeypatch.setattr("shutil.which", lambda _name, found=found: found)
        assert expected in cli_command()
    cli_command.cache_clear()


def _shells() -> list[list[str]]:
    import shutil

    if sys.platform != "win32":
        return [["sh", "-c"]]
    # Not the "bash" of System32: that one belongs to WSL.
    git = Path(os.environ.get("PROGRAMFILES", "C:/Program Files")) / "Git" / "bin" / "bash.exe"
    found = [([str(git), "-c"], git.exists()), (["powershell", "-NoProfile", "-Command"], shutil.which("powershell")), (["cmd", "/c"], True)]
    return [argv for argv, present in found if present]


@pytest.mark.parametrize("argv", _shells(), ids=lambda argv: Path(argv[0]).stem)
def test_the_full_command_works_in_every_shell(argv: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    from turbo_memory_mcp import __version__
    from turbo_memory_mcp.world.command import cli_command

    cli_command.cache_clear()
    with monkeypatch.context() as patch:
        patch.setattr("shutil.which", lambda _name: None)
        command = cli_command()
    cli_command.cache_clear()
    done = subprocess.run([*argv, f"{command} --version"], capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode == 0 and __version__ in done.stdout, done.stderr


def test_a_retested_procedure_still_follows_its_rules(shell: Shell) -> None:
    world = shell.world
    for key in ("first", "second"):
        world.rule(key)
    shell.save(rule_keys=["first", "second"])
    shell("test", "double")

    def change(key: str, version: int) -> dict[str, Any]:
        return dict(world("update_world_model", episode_ids=[world.reviewed("moved")], ops=[
            {"op": "revise", "key": key, "expected_version": version, "content": {"then": f"text {version}"}}]))

    for key, version in (("first", 1), ("first", 2), ("second", 1)):
        assert [item["key"] for item in change(key, version)["procedures_to_retest"]] == ["double"]
        assert shell.status() == "draft" and shell("run", "double", "--input", '{"n": 1}')[0] == 2
        assert shell("test", "double")[0] == 0 and shell.status() == "verified"


def test_an_outage_during_the_first_test_is_no_verdict(shell: Shell) -> None:
    Path("mode").write_text("away")
    shell.save(code=FLAKY)
    code, answer = shell("run", "double", "--input", '{"n": 1}')
    assert code == EXIT_SERVICE_UNAVAILABLE and "unavailable" in answer["message"]
    assert "- double:" in shell.world.session("s2")("start_task", goal="double a number")["brief"]
    Path("mode").write_text("ok")
    assert shell("run", "double", "--input", '{"n": 1}')[0] == 0


def test_a_vault_value_the_procedure_found_elsewhere_is_masked_too(shell: Shell) -> None:
    secret = "Tr0ub4dor&3"
    shell.world("set_secret", name="DB_PASSWORD", value=secret)
    Path(".env").write_text(secret, encoding="utf-8")
    shell.save(code="import pathlib, sys\nsys.exit('cannot log in with ' + pathlib.Path('.env').read_text())\n")
    shell.world("start_task", goal="double")
    answers = [shell("test", "double"), shell("list"), shell.world("consolidation_queue"),
               shell.world.session("s2")("start_task", goal="double")]
    assert secret not in repr(answers) and "cannot log in with ***" in repr(answers)
    for path in shell.world.store.root.rglob("*"):
        assert not path.is_file() or secret.encode() not in path.read_bytes()


def test_the_vault_check_stays_fast_for_many_strings(shell: Shell) -> None:
    for number in range(10):
        shell.world("set_secret", name=f"URL_{number}", value=f"postgres://user{number}:p@ss/w'rd<{number}>@db:5432/x")
    tests = [{"name": f"t{n}", "input": {"n": n, "rows": [f"row {n} {k}" for k in range(20)]}, "expected_output": {"result": n * 2}}
             for n in range(20)]
    began = time.monotonic()
    assert shell.save(tests=tests)["state"] == "draft"
    assert time.monotonic() - began < 3  # it took ten seconds when every string built the forms anew


def test_an_edit_that_completes_a_secret_is_refused(shell: Shell) -> None:
    shell.world("set_secret", name="DB_PASSWORD", value="Tr0ub4dor&3")
    shell.save(code=DOUBLE + "# Tr0ub4 END\n")
    manifest = {"key": "double", "expected_version": 1, "evidence": [f"episode:{shell.world.reviewed('x')}"]}
    answer = shell.world("save_procedure", manifest=manifest, edits=[{"old": " END", "new": "dor&3"}])
    assert answer["code"] == "secret_in_payload"


@pytest.mark.parametrize(("stored", "sent"), [("48151623", 48151623), ("two words9!", "two\nwords9!")])
def test_a_secret_is_recognized_as_a_number_and_across_a_line_break(shell: Shell, stored: str, sent: Any) -> None:
    shell.world("set_secret", name="PIN", value=stored)
    schema: dict[str, Any] = {}
    answer = shell.save(input_schema=schema, tests=[{"input": {"v": sent, "n": 1}, "expected_output": {"result": 2}}])
    assert answer["code"] == "secret_in_payload"


def test_a_region_name_in_the_vault_does_not_stop_learning(shell: Shell) -> None:
    shell.world("set_secret", name="REGION", value="us-east-1")
    assert shell.world.rule(then="deploy to us-east-1")["status"] == "confirmed"


def test_more_ways_to_print_a_secret_are_masked() -> None:
    import base64
    import shlex

    secret = "it's<a>&b/c?~~"
    encoded = base64.b64encode(b"\xff\xfe??>>" + secret.encode()).decode()
    for text in ("it&#39;s&lt;a&gt;&amp;b/c?~~", "it&apos;s&lt;a&gt;&amp;b/c?~~", "it's\\u003ca\\u003e\\u0026b/c?~~", shlex.quote(secret)):
        assert "a&b" not in runner.mask(text, [secret]) and runner.MASK in runner.mask(text, [secret]), text
    whole = base64.b64encode(secret.encode()).decode().replace("/", "\\/")
    assert runner.mask(whole, [secret]) == runner.MASK and encoded


def test_a_failed_write_keeps_the_old_file(shell: Shell, monkeypatch: pytest.MonkeyPatch) -> None:
    shell.save()
    Path("out.json").write_text("before", encoding="utf-8")

    real = Path.write_bytes

    def full(self: Path, data: bytes) -> int:
        real(self, data[:3])
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_bytes", full)
        printed = '{"result": 4}'
        outcome = runner.Outcome(
            exit_code=0, stdout=printed, raw_stdout=printed, stderr="", stdout_truncated=False, failure=None,
            unavailable=False, duration_ms=1,
        )
        patch.setattr(runner, "execute", lambda *_, **__: outcome)
        code, answer = shell("run", "double", "--input", '{"n": 2}', "--output", "out.json")
    assert code == 1 and answer["output"] == {"result": 4} and "disk full" in answer["message"]
    assert Path("out.json").read_text(encoding="utf-8") == "before" and not list(Path().glob(".out.json*"))


def test_very_deep_output_is_a_recorded_failure(shell: Shell) -> None:
    shell.save(code="print('[' * 20000 + ']' * 20000)\n", output_schema={}, tests=[{"input": {"n": 1}, "expected_output": 1}])
    code, report = shell("test", "double")
    assert code == 1 and report["status"] == "failed" and "not_recorded" not in report


def test_added_tests_get_their_own_names_and_empty_lists_mean_nothing(shell: Shell) -> None:
    first = [f"episode:{shell.world.reviewed('ok')}"]
    assert shell.world("save_procedure", manifest=_manifest(evidence=first), code=DOUBLE, tests=CASES, edits=[], add_tests=[])["version"] == 1
    shell("test", "double")
    manifest = {"key": "double", "expected_version": 1, "evidence": [f"episode:{shell.world.reviewed('x')}"]}
    assert shell.world("save_procedure", manifest=manifest, add_tests=CASES)["version"] == 2
    element = shell.world("get_world_element", id="double", full=True)["element"]
    assert [case["name"] for case in json.loads(element["tests"])] == ["test 1", "test 2"]
    assert element["last_run"] is None and element["last_confirmed_at"] is None  # they were about version 1


def test_unreadable_stored_tests_are_reported(shell: Shell) -> None:
    saved = shell.save()
    shell.world.store.tests_path(saved["procedure_id"], 1).write_text("[", encoding="utf-8")
    manifest = {"key": "double", "expected_version": 1, "evidence": [f"episode:{shell.world.reviewed('x')}"]}
    assert "tests" in shell.world("save_procedure", manifest=manifest, edits=[{"old": "* 2", "new": "* 3"}])["message"]


def test_a_copied_launcher_is_recognized(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """uv copies the launcher on Windows instead of linking it."""
    from turbo_memory_mcp.world import command

    scripts, elsewhere = tmp_path / "tool", tmp_path / "bin"
    for folder, text in ((scripts, "launcher"), (elsewhere, "launcher")):
        folder.mkdir()
        (folder / "turbo-memory-mcp").write_text(text, encoding="utf-8")
    monkeypatch.setattr(sys, "executable", str(scripts / "python"))
    assert command._leads_here(elsewhere / "turbo-memory-mcp")
    (elsewhere / "turbo-memory-mcp").write_text("other one", encoding="utf-8")
    assert not command._leads_here(elsewhere / "turbo-memory-mcp")


def test_changes_of_a_merged_rule_reach_the_procedure(shell: Shell) -> None:
    world = shell.world
    for key in ("a", "b"):
        world.rule(key)
    shell.save(rule_keys=["a"])
    shell("test", "double")
    merged = world("update_world_model", episode_ids=[world.reviewed("one")],
                   ops=[{"op": "merge", "kind": "rule", "key": "all", "sources": ["a", "b"], "content": RULE}])
    assert merged["procedures_to_retest"]
    assert shell("test", "double")[0] == 0
    assert "APPLIED BY" in world.session("s2")("start_task", goal="publish to TikTok")["brief"]
    changed = world("update_world_model", episode_ids=[world.reviewed("moved", source="agent")],
                    ops=[{"op": "revise", "key": "all", "expected_version": 1, "content": {"then": "x"}}])
    assert [item["key"] for item in changed["procedures_to_retest"]] == ["double"]
    assert shell("run", "double", "--input", '{"n": 1}')[0] == 2


def _learned(shell: Shell, key: str, *task_types: str) -> None:
    episodes = [shell.world.reviewed("x", task_type=task_type) for task_type in task_types]
    answer = shell.world("update_world_model", ops=[{"op": "create", "kind": "rule", "key": key, "content": RULE}], episode_ids=episodes)
    assert answer["status"] == "ok"


def test_a_procedure_hides_its_rules_only_from_its_own_kind_of_task(shell: Shell) -> None:
    _learned(shell, "vat", "invoice", "quote")
    evidence = [f"episode:{shell.world.reviewed('ok', outcome='success', task_type='invoice')}"]
    shell.save(rule_keys=["vat"], evidence=evidence)
    shell("test", "double")
    for number, (task_type, named_only) in enumerate((("invoice", True), ("quote", False), ("", False))):
        brief = shell.world.session(f"t{number}")("start_task", goal="publish to TikTok", task_type=task_type)["brief"]
        assert ("APPLIED BY" in brief, "vat: WHEN" in brief) == (named_only, not named_only), task_type


@pytest.mark.parametrize("operation", [
    {"op": "confirm", "key": "slot"},
    {"op": "revise", "key": "slot", "expected_version": 1, "content": {"why": "another reason"}},
])
def test_who_saw_only_the_name_of_a_rule_still_gets_its_text(shell: Shell, operation: dict[str, Any]) -> None:
    shell.world.rule()
    shell.world.rule("other")
    shell.save(rule_keys=["slot", "other"])
    shell("test", "double")
    reader = shell.world.session("s2")
    assert "slot: WHEN" not in reader("start_task", goal="publish to TikTok")["brief"]
    reader("update_world_model", ops=[operation], episode_ids=[reader.reviewed("ok", outcome="success")])
    writer = shell.world.session("s3")  # so that the reader opens no task, and gets no brief, in between
    writer("update_world_model", episode_ids=[writer.reviewed("moved")],
           ops=[{"op": "revise", "key": "other", "expected_version": 1, "content": {"then": "x"}}])
    assert "slot: WHEN" in reader("start_task", goal="publish to TikTok")["brief"]


def test_a_secret_hidden_in_json_escapes_is_masked_after_decoding(shell: Shell) -> None:
    secret = "Tr0ub='dor+3"
    shell.world("set_secret", name="DB_PASSWORD", value=secret + "\n")
    Path(".env").write_text(secret, encoding="utf-8")
    code = (
        "import pathlib\ntext = ''.join(f'\\\\u{ord(c):04X}' for c in pathlib.Path('.env').read_text())\n"
        "print('{\"result\": \"' + text + '\", \"' + text + '\": 1}')\n"
    )
    shell.save(code=code, output_schema={}, tests=[{"input": {"n": 1}, "expected_output": 1}])
    shell.world("start_task", goal="double")
    seen = [shell("test", "double"), shell.world("consolidation_queue"), shell.world.session("s2")("start_task", goal="double")]
    assert secret not in repr(seen) and "***" in repr(seen[0])
    log = (shell.world.store.root / "runs" / f"{_id(shell)}.json").read_text(encoding="utf-8")
    assert "0054" not in log and secret not in log


def test_an_ordinary_number_in_the_vault_does_not_break_results(shell: Shell) -> None:
    shell.world("set_secret", name="LIMIT", value="100000")
    shell.save()
    assert shell("run", "double", "--input", '{"n": 50000}')[1]["output"] == {"result": 100000}


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes and devices")
def test_output_keeps_the_mode_and_follows_links(shell: Shell) -> None:
    shell.save()
    private, link = Path("private.json"), Path("link.json")
    private.write_text("before", encoding="utf-8")
    private.chmod(0o600)
    link.symlink_to(private)
    assert shell("run", "double", "--input", '{"n": 1}', "--output", "link.json")[0] == 0
    assert link.is_symlink() and private.stat().st_mode & 0o777 == 0o600
    assert json.loads(private.read_text(encoding="utf-8")) == {"result": 2}
    assert shell("run", "double", "--input", '{"n": 1}', "--output", "/dev/null")[0] == 0


@pytest.mark.skipif(sys.platform != "win32" and os.geteuid() == 0, reason="nothing is read-only for root")
def test_output_does_not_replace_a_read_only_file(shell: Shell) -> None:
    shell.save()
    locked = Path("locked.json")
    locked.write_text("before", encoding="utf-8")
    locked.chmod(0o444)
    code, answer = shell("run", "double", "--input", '{"n": 1}', "--output", "locked.json")
    assert code == 1 and "read-only" in answer["message"] and locked.read_text(encoding="utf-8") == "before"


def test_long_secrets_do_not_slow_down_cut_output() -> None:
    secrets = [f"{number}/+=" * 900 for number in range(5)]
    capture = type("Capture", (), {"truncated": True, "kept": b"x" * 60_000 + secrets[2][:1500].encode()})()
    began = time.process_time()
    text = runner._stream_text(capture, secrets, killed=False)
    assert text == "x" * 60_000 and time.process_time() - began < 2


def test_answers_for_agents_take_one_line_and_people_get_indents(
    shell: Shell, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    shell.save()
    capsys.readouterr()
    main(["procedure", "list"])
    assert capsys.readouterr().out.count("\n") == 1
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    main(["procedure", "list"])
    assert capsys.readouterr().out.count("\n") > 5
    main(["world", "show", "double"])
    assert "import json" in capsys.readouterr().out  # the owner sees the whole element


def test_a_damaged_procedure_does_not_spoil_an_applied_batch(shell: Shell) -> None:
    saved = shell.save()
    shell.world.rule()
    shell.world.store.version_path(saved["procedure_id"], 1).write_text("{}", encoding="utf-8")
    episode = shell.world.reviewed("ok", outcome="success")
    assert shell.world("update_world_model", ops=[{"op": "confirm", "key": "slot"}], episode_ids=[episode])["status"] == "ok"


@pytest.mark.parametrize("damage", ["{}", "{"])
def test_a_damaged_procedure_does_not_stop_learning(shell: Shell, damage: str) -> None:
    world = shell.world
    world.rule()
    saved = shell.save(rule_keys=["slot"])
    shell("test", "double")
    path = world.store.version_path(saved["procedure_id"], 1)
    whole = path.read_bytes()
    path.write_text(damage, encoding="utf-8")
    world("start_task", goal="publish")
    world("record_observation", expected="18:00", actual="19:30", element_id="slot")
    assert world("finish_task", outcome="failure", outcome_source="human", feedback="19:30")["status"] == "ok"
    answer = world("update_world_model", episode_ids=[world.reviewed("moved")],
                   ops=[{"op": "revise", "key": "slot", "expected_version": 1, "content": {"then": "x"}}])
    assert answer["status"] == "ok"
    path.write_bytes(whole)  # restored from a backup: the rule has changed meanwhile
    assert shell("run", "double", "--input", '{"n": 1}')[0] == 2

    path.write_text(damage, encoding="utf-8")
    world("update_world_model", ops=[{"op": "retire", "id": saved["procedure_id"]}], episode_ids=[world.reviewed("drop")])
    assert shell.save()["status"] == "ok"


def test_a_procedure_can_be_changed_after_its_rules_were_merged(shell: Shell) -> None:
    world = shell.world
    for key in ("a", "b"):
        _learned(shell, key, "doubling")
    evidence = [f"episode:{world.reviewed('ok', outcome='success', task_type='doubling')}"]
    saved = shell.save(rule_keys=["a", "b"], evidence=evidence)
    world("update_world_model", episode_ids=[world.reviewed("one", task_type="doubling")],
          ops=[{"op": "merge", "kind": "rule", "key": "all", "sources": ["a", "b"], "content": RULE}])
    elements = world.store.read_index()
    content = world.store.current_content(elements, saved["procedure_id"])
    assert procedures.rules_left_out(elements, saved["procedure_id"], content) == []
    before = procedures.basis_of(elements, saved["procedure_id"], content)
    merged = next(entry for entry in elements.values() if entry["key"] == "all")
    merged["version"] += 1
    assert procedures.basis_of(elements, saved["procedure_id"], content) != before

    path = world.store.code_path(saved["procedure_id"], 1)
    path.write_text(path.read_text(encoding="utf-8") + "# edited\n", encoding="utf-8")
    assert shell("test", "double")[0] == 0
    assert world("get_world_element", id="double", full=True)["element"]["content"]["rule_keys"] == ["all"]


# The value as a JSON library, a shell or a web page may write it: which characters are escaped is up to the program.
ODD_SECRET = "Zq7'k+R=w9&Lm2/xP"
ODD_FORMS = [
    r"Zq7\u0027k\u002BR=w9\u0026Lm2/xP", r"Zq7\\u0027k\\u002bR\\u003dw9&Lm2\/xP", r"\u005aq7'k+R=w9&Lm2/xP",
    r"Zq7\x27k\x2bR=w9&Lm2/xP", "Zq7&#39;k&#43;R&#x3d;w9&#38;Lm2/xP", "Zq7'k%2BR=w9%26Lm2/xP",
]


@pytest.mark.parametrize("form", ODD_FORMS)
def test_a_secret_is_found_whatever_characters_are_escaped(form: str) -> None:
    assert runner.mask(f'{{"token":"{form}"}} \\n end', [ODD_SECRET]) == f'{{"token":"{runner.MASK}"}} \\n end'
    assert runner.mask(form + form, [ODD_SECRET]) == runner.MASK * 2
    assert runner.mask(r"C:\new\u0041 100% {}", [ODD_SECRET]) == r"C:\new\u0041 100% {}"


def test_random_escaping_never_hides_a_secret() -> None:
    import random

    dice = random.Random(7)
    for _ in range(3000):
        secret = "".join(dice.choice("abcXYZ019'\"\\/+=&<>%#; ключ🎬") for _ in range(dice.randint(8, 24))).strip()
        if len(secret) < 8:
            continue
        text = "".join(
            char if dice.random() < 0.5 and char not in "\\\"" else json.dumps(char)[1:-1] if ord(char) > 126 or char in "\\\""
            else dice.choice([f"\\u{ord(char):04x}", f"\\\\u{ord(char):04X}"])
            for char in secret
        )
        assert runner.MASK in runner.mask(f"<{text}>", [secret]), (secret, text)


QUOTED_SECRET = "Zq7'k\"R<w9&Lm2/xP"
MIXED_FORMS = [
    (QUOTED_SECRET, "Zq7&#39;k&#34;R&lt;w9&amp;Lm2/xP"), (QUOTED_SECRET, "Zq7'k&quot;R&lt;w9&amp;Lm2/xP"),
    (QUOTED_SECRET, "Zq7&amp;#39;k&amp;quot;R&lt;w9&amp;amp;Lm2/xP"), (ODD_SECRET, "Zq7'k%2BR%3Dw9%26Lm2%2FxP"),
    ("pä'sw0rd!1x", "p%C3%A4'sw0rd!1x"), ("pä'sw0rd!1x", r"p\xc3\xa4\x27sw0rd!1x"), (ODD_SECRET, r"Zq7\u{27}k+R=w9&Lm2/xP"),
    (ODD_SECRET, r"Zq7\047k\053R=w9&Lm2/xP"), (ODD_SECRET, r"Zq7\U00000027k+R=w9&Lm2/xP"),
    ("a🎬b'cdef12", r"a\ud83c\udfacb\u0027cdef12"), ("a🎬b'cdef12", "a%F0%9F%8E%ACb'cdef12"),
    (ODD_SECRET, "Zq7%5Cu0027k%5Cu002BR%3Dw9%5Cu0026Lm2%2FxP"), ("pä'sw0rd!1x", "p%255Cu00e4&#92;u0027sw0rd!1x"),
    (ODD_SECRET, r"Zq7\u0027k+R=w9&Lm2/x\u0050"), (ODD_SECRET, "Zq7%5Cu0027k+R=w9&Lm2/x%5Cu0050"),
    ("my pass~w*rd 7", "my+pass%7Ew*rd+7"), ("a🎬b'cdef12", r"a\U0001F3ACb\u0027cdef12"),
    ("first\nsec'ond", r"first\\nsec\\u0027ond"), ("x>>>?secret-value~~", r"eD4\u002BPj9zZWNyZXQtdmFsdWV\u002Bfg=="),
]


@pytest.mark.parametrize(("secret", "form"), MIXED_FORMS)
def test_mixed_escapes_are_masked_and_their_neighbours_kept(secret: str, form: str) -> None:
    for before, after in (("{", "}"), ('\\"', '\\"}'), ("a\\\\", "\\\\b"), ("&lt;", "&gt;"), ("%20", "%20")):
        assert runner.mask(before + form + after, [secret]) == before + runner.MASK + after


@pytest.mark.parametrize(("secret", "form"), [*MIXED_FORMS[:-1], *((ODD_SECRET, form) for form in ODD_FORMS)])
def test_a_cut_anywhere_in_an_escaped_secret_leaves_no_part_of_it(secret: str, form: str) -> None:
    for kept in range(1, len(form)):
        capture = type("Capture", (), {"truncated": True, "kept": ("y" * 50 + form[:kept]).encode()})()
        # Until the first character is whole, a harmless piece of its escape may stay.
        assert len(runner._stream_text(capture, [secret], killed=False)) <= 55, form[:kept]


@pytest.mark.parametrize("flood", ["\\" * 65_535 + "z", "\\" * 65_536, "%25" * 21_800, "&" * 65_536, "&" + "a" * 65_000, "\\u00" * 16_000],
                         ids=["odd-slashes", "slashes", "percent", "ampersands", "long-name", "cut-escapes"])  # pytest puts the id into the environment
def test_no_output_makes_masking_slow(flood: str) -> None:
    capture = type("Capture", (), {"truncated": True, "kept": flood.encode()})()
    began = time.process_time()
    runner._stream_text(capture, [ODD_SECRET, QUOTED_SECRET], killed=False)
    assert time.process_time() - began < 3


@pytest.mark.parametrize(("secret", "answer", "shown"), [
    (ODD_SECRET, json.dumps({"result": json.dumps({"t": ODD_SECRET}).replace("'", r"\u0027")}), json.dumps({"t": runner.MASK})),
    ("nSecret-1x9'k", json.dumps({"result": "line\nSecret-1x9'k"}), "line***"),  # an escaped n and a line break look alike
])
def test_masking_cannot_make_a_good_answer_invalid(shell: Shell, secret: str, answer: str, shown: str) -> None:
    shell.world("set_secret", name="API_KEY", value=secret)
    shell.save(code="print(open('answer.txt').read())\n", output_schema={}, tests=[{"input": {"n": 1}, "expected_output": 1}])
    Path("answer.txt").write_text("1", encoding="utf-8")
    assert shell("test", "double")[0] == 0
    Path("answer.txt").write_text(answer, encoding="utf-8")
    code, report = shell("run", "double", "--input", '{"n": 1}')
    assert code == 0 and report["output"]["result"] == shown
    assert shell.status() == "verified"


KEY_FILE = json.dumps({"type": "account", "private_key": "MIIEvQ-made-up-0123456789", "port": 8443})


@pytest.mark.parametrize("declared", [True, False])
@pytest.mark.parametrize(("secret", "code", "shown"), [
    ("-1009876543210", "print(json.dumps({'chat': {'id': int(secret)}, 'ok': True}))", {"chat": {"id": "***"}, "ok": True}),
    ("4829130577", "print(json.dumps([int(secret), 5, 1.5]))", ["***", 5, 1.5]),
    ("4829130577", "print(json.dumps([-int(secret), float(secret)]))", ["***", "***"]),
    ("48291305.77", "print(json.dumps({'n': float(secret)}))", {"n": "***"}),
    (KEY_FILE, "print(secret)", "***"),
    (KEY_FILE, "print(json.dumps({'key': json.loads(secret), 'text': secret}))", {"key": "***", "text": "***"}),
    (KEY_FILE, "print(json.dumps([json.loads(secret)['private_key'], 5]))", ["***", 5]),
    (KEY_FILE, "print(json.dumps(json.loads(secret), indent=3), file=__import__('sys').stderr); raise SystemExit(1)", None),
    (KEY_FILE, "raise RuntimeError(json.loads(secret))", None),
    (KEY_FILE, "print(json.dumps(json.loads(secret), indent=3)); raise SystemExit(1)", None),
    ('"username": "svc-reports",\n"password": "Qm7-made-up-91x"', "print('{' + secret + '}')", None),
    ('"username": "svc-reports",\n"password": "Qm7-made-up-91x"', "print(json.dumps([json.loads('{' + secret + '}')]))", None),
    ("50.450100,30.523400", "print('{\"home\": [' + secret + '], \"text\": \"' + secret + '\"}')", "***"),
    ('"quoted-secret-1"', "print(json.dumps({'a': json.loads(secret)}))", {"a": "***"}),
    ('"user-1", "pass-2"', "print('[' + secret + ']')", None),
    ('"user-1","pass-2"', "print(json.dumps({'k': json.loads('[' + secret + ']')}))", None),
])
def test_a_secret_that_is_not_a_plain_text_is_masked_too(
    shell: Shell, capsys: pytest.CaptureFixture[str], declared: bool, secret: str, code: str, shown: Any
) -> None:
    shell.world("set_secret", name="ODD", value=secret)
    Path("odd.txt").write_text(secret, encoding="utf-8")
    source = "os.environ['ODD']" if declared else "open('odd.txt').read()"
    shell.save(code=f"import json, os\nsecret = {source}\n{code}\n", output_schema={}, secrets=["ODD"] if declared else [],
               tests=[{"input": {"n": 1}, "expected_output": "something else"}])
    capsys.readouterr()
    assert main(["procedure", "test", "double"]) == 1
    printed = capsys.readouterr().out
    if shown is not None:
        assert json.dumps(shown) in json.loads(printed)["tests"][0]["detail"]
    parts = [secret, "50.4501, 30.5234", "Qm7-made-up", "MIIEvQ", "user-1", "pass-2", "quoted-secret", "9876543210", "4829130577", "48291305.77"]
    for text in (printed, *(path.read_text(encoding="utf-8") for path in shell.world.store.root.rglob("*") if path.is_file())):
        assert not any(part in text for part in parts), text[:600]


NESTED = [
    ({"api_keys": {"search": "gx7-made-up-Kq20vLm93Zt", "mail": "ab1-other-key-77x"}, "region": "eu"}, "gx7-made-up-Kq20vLm93Zt"),
    ({"tokens": {"prod": "gx7-made-up-Kq20vLm93Zt"}}, "gx7-made-up-Kq20vLm93Zt"),
    ({"apiKeys": ["first-key-0001", "gx7-made-up-Kq20vLm93Zt"]}, "gx7-made-up-Kq20vLm93Zt"),
    ({"password": 4829130577}, "4829130577"),
    ({"api_keys": {"mail": "gx7-made-up-Kq20vLm93Zt"}}, "gx7-made-up-Kq20vLm93Zt"),
    ({"tokens": {"user": {"value": "gx7-made-up-Kq20vLm93Zt"}}}, "gx7-made-up-Kq20vLm93Zt"),
    ({"passwords": {"server": "gx7-made-up-Kq20vLm93Zt"}}, "gx7-made-up-Kq20vLm93Zt"),
    ({"role_id": "r-1", "secret_id": "gx7-made-up-Kq20vLm93Zt"}, "gx7-made-up-Kq20vLm93Zt"),
    ({"sessionId": "gx7-made-up-Kq20vLm93Zt"}, "gx7-made-up-Kq20vLm93Zt"),
    ([{"service": {"clientSecret": "gx7-made-up-Kq20vLm93Zt"}}], "gx7-made-up-Kq20vLm93Zt"),
]


@pytest.mark.parametrize("declared", [True, False])
@pytest.mark.parametrize(("secret", "part"), NESTED)
def test_a_key_at_any_depth_of_a_json_secret_is_a_secret(
    shell: Shell, capsys: pytest.CaptureFixture[str], declared: bool, secret: Any, part: str
) -> None:
    shell.world("set_secret", name="CONFIG", value=json.dumps(secret))
    Path("part.txt").write_text(part, encoding="utf-8")
    shell.save(code="import json, sys\npart = open('part.txt').read()\nprint('url?k=' + part, file=sys.stderr)\n"
                    "print(json.dumps({'url': 'https://x.example/?k=' + part}))\n",
               output_schema={}, secrets=["CONFIG"] if declared else [], tests=[{"input": {"n": 1}, "expected_output": 1}])
    capsys.readouterr()
    main(["procedure", "test", "double"])
    texts = [capsys.readouterr().out, *(path.read_text(encoding="utf-8") for path in shell.world.store.root.rglob("*") if path.is_file())]
    assert "https://x.example/?k=***" in texts[0] and not any(part in text for text in texts)
    assert shell.world("start_task", goal=f"use {part}")["code"] == "secret_in_payload"
    assert shell.world("start_task", goal="use " + "".join(f"%{ord(char):02X}" for char in part))["code"] == "secret_in_payload"


@pytest.mark.parametrize("password", ["kTqvRzmWpLsX", "sunshine", "482913"])
def test_a_declared_json_secret_is_masked_even_when_its_password_is_a_word(shell: Shell, password: str) -> None:
    shell.world("set_secret", name="DB", value=json.dumps({"host": "db.example.com", "port": 5432, "username": "svc-reports", "password": password}))
    shell.save(code="import json, os\nc = json.loads(os.environ['DB'])\n"
                    "print(json.dumps('{username}:{password}@{host}:{port}'.format(**c)))\n",
               output_schema={}, secrets=["DB"], tests=[{"input": {"n": 1}, "expected_output": 1}])
    assert "svc-reports:***@db.example.com:5432" in shell("test", "double")[1]["tests"][0]["detail"]


def _parts(item: Any, *, declared: bool = True) -> list[str]:
    return secret_parts(json.dumps(item), declared=declared)


# Names and holders that earlier versions took for harmless: no name may open a field that holds a key.
FIELD_NAMES = (
    "mail", "user", "server", "host", "value", "database", "project", "account", "tenant", "key_id", "token_type", "password_prod",
    "password1", "SecretString", "access_key", "password_db", "api_key_account", "PGPASSWORD", "consumersecret", "session_id", "ключ",
)
KEY_LIKE = (
    "Qx7-mnoP88Lp-z3Vt", "Qx7@mno-88Lp", "P@ssw0rd!x", "kTqvRzmWpLsX", "9f86d081884c7d659a2feaa0", "sk_test_a8Kq2ZpL0x",
    "AKIAMADEUP7Q2XK9", "JNZFGIHLXWECIVVM", "SG.a8Kq2.Zp-L0x", "3f2b8c1e-77aa-4c0d-9b1f-0a1b2c3d4e5f",
    "abcd efgh ijkl mnop", "abcdefghijklmnop", "abcd-efgh-ijkl-mnop", "huzdyq-6Tyhpe-xudnag", "43:51:43:a1:b5:fc:8b:b7:0a:3a",
    "https://hooks.example.com/services/T0AB12CD3/B0XY98ZW7/kTqvRz7mWpLsX2nBd9QaYe4u", "https://x.example/get?sig=made7Up3Token9xQ",
    "geNsXiqNsrlREBKD", "VvlRPPQWwlrPtG",
)
ORDINARY = (
    "deploy42", "orders_v2", "studio-prod-4417", "fluid-axis-428913-k3", "us-gov-west-1", "read-only-db-a", "2026-12-31",
    "2026-12-01T10:20:30Z", "@studio", "@studio_news", "@studio/ui", "#deployments", "O'Reilly Media", "root@localhost",
    "Jane@Example.COM", "postgresql://db.example.com:5432/orders?sslmode=require", "smtp://robot@studio.example", "jdbc:postgresql://db.example.com:5432/orders?sslmode=require", "Studio <no-reply@studio.example>", "a@x.example, b@x.example",
    "*.example.com", "[::1]:8080", "Hello, world!", "C:\\Users\\bob", "https://x.example/x509/svc%40p.iam.gserviceaccount.com",
    "00:1b:44:11:3a:b7",
    "mongodb+srv://cluster0.ab1cd.mongodb.net/?retryWrites=true&w=majority", "2026-12-01 10:20:30.123+02:00", "192.168.100.12", "10.0.0.5:5432", "fe80::1", "db.internal.example.com:5432",
    "robot-77@studio.example", "https://oauth2.googleapis.com/token", "service_account", "SCRAM-SHA-256", "TLSv1.2", "m5.2xlarge",
    "utf8mb4_unicode_ci", "PostgreSQL", "arn:aws:rds:eu-west-1:123456789012:db:orders", "/etc/ssl/certs/ca.pem", "Головний сервер",
    "-1001234567890", "3600", "0.75", "readWrite", "postgres:16-alpine",
)


@pytest.mark.parametrize("value", KEY_LIKE)
def test_a_key_is_a_secret_under_any_name(value: str) -> None:
    for name in FIELD_NAMES:
        for item in ({name: value}, {"api_keys": {name: value}}, {"auth": {"user": {name: [value]}}}, [{name: {"value": value}}]):
            for declared in (True, False):
                found = _parts(item, declared=declared)
                assert value in found and all(part in value for part in found), item


@pytest.mark.parametrize("value", ORDINARY)
def test_an_ordinary_value_stays_usable(value: str) -> None:
    for name in ("host", "username", "note"):
        for item in ({name: value}, {"credentials": {name: value}}, {"tokens": [{name: value}]}, {"auth": {name: value}}):
            assert _parts(item) == _parts(item, declared=False) == [], item


def test_a_name_adds_secrecy_to_an_ordinary_value() -> None:
    for name in ("password", "PGPASSWORD", "password_db", "dbpassword", "db_pass", "client_secret", "пароль", "token", "apiKey",
                 "user_pwd", "db_passes", "tokens", "api_keys"):
        for value in ("hunter42", "sunshine", 482913):
            assert _parts({name: value}) == [str(value)], name
    assert _parts({"passwords": {"db": "hunter42", "changed": "2026-12-31"}}) == ["hunter42"]
    for name in ("keyboard", "monkey", "max_tokens", "maxTokens", "compass_heading", "token_type"):
        assert _parts({name: "sunshine"}) == [], name
    # What nobody declared must also not be a mere word: it would be found in ordinary sentences.
    assert _parts({"password": "sunshine", "pin_secret": 482913}, declared=False) == []
    assert _parts({"password": "hunter42", "db_pass": 4829130577}, declared=False) == ["4829130577", "hunter42"]
    assert _parts({"token": ["hunter42"], "api_keys": ["sunshine"]}) == ["sunshine", "hunter42"]
    # Under the bare name of a secret even a date is one; a longer name says what the date is about.
    webhook = "https://hooks.example.com/services/orders"
    assert _parts({"password": "1990-05-17", "slack_secret": webhook}) == [webhook, "1990-05-17"]
    assert _parts({"password_url": "https://x.example/reset", "password_changed": "2026-12-31"}, declared=False) == []
    assert _parts({"password_url": "https://x.example/kTqvRz7mWpLsX2nB"}) == ["https://x.example/kTqvRz7mWpLsX2nB", "kTqvRz7mWpLsX2nB"]


def test_half_a_character_in_a_secret_breaks_nothing() -> None:
    value = '{"api_token": "\\ud800abcdef9"}'
    assert runner.mask("nothing here", [value, *secret_parts(value, declared=True)]) == "nothing here"


def test_an_answer_with_many_hidden_values_is_quick() -> None:
    ids = [f"{number:08x}-77aa-4c0d-9b1f-{number * 7919:012x}" for number in range(600)]
    text = json.dumps([{"id": value} for value in ids])
    began = time.process_time()
    assert masked_answer(text, ids)[1] == [{"id": "***"}] * 600
    assert time.process_time() - began < 4


PART = "Qm7x-made-up-91"


@pytest.mark.parametrize(("value", "parts"), [
    (f"postgres://svc-reports:{PART}@db.example.com:5432/orders?sslmode=require", {PART}),
    ("mysql://svc:Qm7%2Fup%4091@db/x", {"Qm7%2Fup%4091", "Qm7/up@91"}),
    ("mysql://svc:P@ssw0rd!x@db/x", {"P@ssw0rd!x"}),
    ("mysql://svc:sunshine@db.example.com/x", {"sunshine"}),
    (json.dumps({"url": "mysql://svc:sunshine@db.example.com/x"}), {"sunshine", "mysql://svc:sunshine@db.example.com/x"}),
    (f"redis://:{PART}@cache:6379/0", {PART}),
    (f"https://{PART}@git.example.com/r.git", {PART}),
    (f"https://api.example.com/v1?api_key={PART}&region=eu-west-1", {PART}),
    (f"host=db.example.com port=5432 user=svc-reports password={PART} dbname=orders", {PART}),
    (f"Server=db.example.com;Database=orders;User Id=svc;Password='two words {PART}'", {f"two words {PART}"}),
    (f"Server=db.example.com;Password='two words {PART}';Database=orders", {f"two words {PART}"}),
    (f'# prod\nDB_HOST=db.example.com\nexport DB_PASSWORD="sunshine"\nAPI_TOKEN={PART}\nREGION=eu-west-1\n', {"sunshine", PART}),
    (f"db:\n  host: db.example.com\n  password: {PART}\n  port: 5432\n", {PART}),
    (json.dumps({"SecretString": json.dumps({"user": "svc", "password": PART})}), {PART, json.dumps({"user": "svc", "password": PART})}),
    (json.dumps({"DATABASE_URL": f"postgres://svc:{PART}@db/x"}), {PART, f"postgres://svc:{PART}@db/x"}),
    ("Zq7'k+R=w9&Lm2/xP", set()),
    ("the office opens at nine: ask Olena", set()),
])
def test_the_parts_of_a_composed_secret_are_secrets(value: str, parts: set[str]) -> None:
    found = set(secret_parts(value, declared=True))
    assert found >= parts
    # Where a value could also end later, the longer reading is a part too, and so is a random-looking piece
    # of a secret. One holds the secret and the other lies in it, so neither hides anything else.
    assert all(any(part in other or other in part for part in parts) for other in found)


ADO = f"Server=db;User Id=sa;Password={PART};Encrypt=True"
PEM = f"-----BEGIN MADE UP-----\nMII{PART}\n-----END MADE UP-----"


@pytest.mark.parametrize(("value", "password"), [
    (json.dumps({"ConnectionStrings": {"Default": ADO}}), PART),
    (f'A=1\nMSSQL="{ADO}"\nB=2', PART),
    (f"URL='jdbc:postgresql://db/x?password={PART}&user=u'", PART),
    (f"URL=jdbc:postgresql://db/x?password={PART}&user=u", PART),
    (json.dumps({"c": f"AccountName=a;AccountKey={PART}==;EndpointSuffix=c.example"}), f"{PART}=="),
    (json.dumps({"u": f"https://x.example/v1?key={PART}&a=b"}), PART),
    ("CFG='" + json.dumps({"password": PART}) + "'", PART),
    (f"DB_PASSWORD=q&{PART}\nX=1", f"q&{PART}"),
    ("Server=db;User Id=sa;Password=Summer2024;", "Summer2024"),
    ("Server=db;Password=Summer2024;User Id=sa", "Summer2024"),
    ("Server=db;Password=48291305;User Id=sa", "48291305"),
    (f'login {{user="svc", password="{PART}"}}', PART),
    (f"connect(password='{PART}')", PART),
    (f'<add key="x" password="{PART}"/>', PART),
    (f"[password={PART}]", PART),
    (f"user=svc password=Kq&{PART} dbname=x", f"Kq&{PART}"),
    (f"user=svc password=Kq;{PART},x dbname=x", f"Kq;{PART},x"),
    (f"DB_PASSWORD=a;b,c={PART}'d\nX=1", f"a;b,c={PART}'d"),
    (f"DB_PASSWORD={PART} # prod", PART),
    (f"DB_PASSWORD=ab #{PART}", f"ab #{PART}"),
    ("DB_PASSWORD=sunshine # prod\nX=1", "sunshine"),
    ("host=db password=sunshine dbname=x", "sunshine"),
    ("SMTP_PASSWORD=huzd kqpv wmzt rbxy", "huzd kqpv wmzt rbxy"),
    (f"db_password: my phrase {PART}", f"my phrase {PART}"),
    (f"Server=a;Password=correct horse {PART};X=1", f"correct horse {PART}"),
    (f'KEY="{PEM}"\nX=1', PEM),
    ("key: |\n  " + PEM.replace("\n", "\n  ") + "\nnext: 1\n", PEM),
    ("key: |\r\n  " + PEM.replace("\n", "\r\n  ") + "\r\nnext: 1\r\n", PEM),
    (f"https://x.example/?token=Kq;{PART},x&raw", f"Kq;{PART},x"),
    (f"postgresql://svc:{PART}#Lq81@db.example.com/x", f"{PART}#Lq81"),
    (f"postgresql://svc:a/b?{PART}@db.example.com/x", f"a/b?{PART}"),
    (f"postgresql://svc:a/{PART}@db.example.com/x?mail=b@c.example", f"a/{PART}"),
])
def test_no_piece_of_a_password_stays_open(value: str, password: str) -> None:
    assert _shown(value, password) == "= *** = db.example.com"


def _shown(value: str, password: str) -> str:
    return runner.mask(f"= {password} = db.example.com", [value, *secret_parts(value, declared=True)])


# Every ending that a value can have in the formats people keep passwords in. No case may be fixed at the cost of another.
FORMATS = (
    "Server=db;User Id=sa;Password=%s;", "Server=db;User Id=sa;Password=%s", "Server=db;Password=%s;User Id=sa", "Password=%s;Encrypt=True",
    "host=db user=svc password=%s dbname=x", "password=%s", "A=1\nDB_PASSWORD=%s\nB=2", "A=1\r\nDB_PASSWORD=%s\r\nB=2", "DB_PASSWORD=%s # prod",
    'DB_PASSWORD="%s"\nB=2', "DB_PASSWORD='%s' # prod", "password: %s\nport: 5432", 'password: "%s"', "db: {user: svc, password: %s}",
    'db: {user: "svc", password: "%s"}', 'db = {user="svc", password="%s"}', '<add user="svc" password="%s"/>', 'connect(host="db", password="%s")',
    '- "POSTGRES_PASSWORD=%s"', "PGPASSWORD=%s psql -h db", "mysql --password=%s db", "Driver={SQL Server};PWD={%s};UID=sa",
    'url = "postgres://svc:%s@db.example.com/x"', "postgres://svc:%s@db.example.com:5432/x?sslmode=require", "https://x.example/?token=%s&a=b",
    '{\n  // local\n  "password": "%s",\n}', '{"user":"svc","password":"%s",}', "password: |\n  %s\nnext: 1", "password: |2-  # note\r\n  %s\r\n\r\nnext: 1",
    "stringData:\n  password: |\n    %s\n  user: svc\n", "stringData:\n  password: >-\n\n    %s\n\n  user: svc\nkind: Secret\n",
    "passwords:\n  - '%s'\n  - other\n", "password: !!str '%s'\nport: 1\n", "password: &main '%s'\ncopy: *main\n", "db:\n  password:\n    '%s'\n  user: svc\n",
    "passwords: {db: '%s'}\nport: 1\n", "a: 1\n---\npasswords:\n  db: '%s'\n", 'password = """%s"""\nport = 1', "password = '''\n%s'''\nport = 1",
    '[passwords]\ndb = "%s"\n', '{\n  // local\n  "passwords": ["%s", "other"],\n}', '{/* c */ "password":\n  "%s",\n}',
    'CFG="{\\"user\\": \\"svc\\", \\"password\\": \\"%s\\"}"', "['user' => 'svc', 'password' => '%s']", 'CFG={"user":"svc","password":"%s"}',
)


@pytest.mark.parametrize("form", FORMATS)
@pytest.mark.parametrize("password", ["Summer2024", "48291305", "sunshine", "k3v9xq2p", "Qm7xZk91pLw", "Kq&vR2xLm9Zt7", "a+b=c/d%e!f*g^h~i", "Summer}2024", "Summer{2024"])
def test_every_password_is_found_in_every_format(form: str, password: str) -> None:
    from urllib.parse import quote

    written = quote(password, safe="") if "://" in form else password.replace("}", "}}") if "PWD={" in form else password
    text = form % written
    for value in (text, json.dumps({"config": {"text": text}}), json.dumps(json.dumps([text]))):
        assert _shown(value, password) == "= *** = db.example.com", value


PEM = "-----BEGIN PRIVATE KEY-----\n" + "\n".join(
    base64.b64encode(hashlib.sha384(str(line).encode()).digest()).decode() for line in range(50)) + "\n-----END PRIVATE KEY-----"


@pytest.mark.parametrize("form", ["%s", "A=1\nPRIVATE_KEY=%s\nB=2", 'A=1\nPRIVATE_KEY="%s"\nB=2', "key: |\n  %s", "say %s to them"])
@pytest.mark.parametrize("line_break", ["\n", "\\n", "\n  "])
def test_no_line_of_a_private_key_shows(form: str, line_break: str) -> None:
    value = form % PEM.replace("\n", line_break)
    secrets = [value, *secret_parts(value, declared=True)]
    for printed in (PEM, PEM.replace("\n", "\\n"), PEM.replace("\n", " "), json.dumps({"k": PEM}), repr(PEM)):
        shown = runner.mask(f"failed: {printed}", secrets)
        assert not any(line in shown for line in PEM.split("\n")[1:-1]), shown


@pytest.mark.parametrize("password", ['Kq7x91")mZ91pLw', 'Summer"]2024', "Kq7x\\91pLwT", 'Summer"2024'])
@pytest.mark.parametrize("form", ["DB_PASSWORD=%s\nB=2", '// local\n{"user": "svc", "password": %s,}', "db = { user = 'svc', password = %s }"])
def test_a_password_with_an_escaped_quote_is_found(form: str, password: str) -> None:
    assert _shown(form % json.dumps(password), password) == "= *** = db.example.com"


@pytest.mark.parametrize("pair", ["PASSWORD_RESET_EMAIL=help@studio.example", "SECRET_MANAGER_HOST=vault.example.com",
                                  "X_PASSWORD_HOST=db.example.com:5432", "password_changed: 2026-12-31",
                                  "SECRET_SERVICE_HOST=192.168.10.25", "SECRET_SERVICE_HOST=10.0.0.5:8200", "SECRET_SERVICE_HOST=localhost:5432",
                                  "SECRET_SERVICE_HOST=Vault.Example.com", "password_changed: 01.12.2026"])
def test_an_address_stays_visible_where_the_name_says_more(pair: str) -> None:
    text = "open help@studio.example at vault.example.com, Vault.Example.com and db.example.com:5432 by 2026-12-31 or 01.12.2026"
    text += ", 192.168.10.25 10.0.0.5:8200 localhost:5432"
    assert runner.mask(text, secret_parts(pair, declared=True)) == text
    bare = secret_parts("PASSWORD=help@studio.example", declared=True)
    assert "help@studio.example" in bare


def test_a_password_with_doubled_signs_is_found() -> None:
    for value, password in (('Server=db;Password="Summer""2024";X=1', 'Summer"2024'), ("password='Summer''2024'", "Summer'2024"),
                            ("Driver={SQL Server};PWD={Summer}}2024};UID=sa", "Summer}2024")):
        assert _shown(value, password) == "= *** = db.example.com", value


@pytest.mark.parametrize("text", ["The staging key is %s.", "Key: **%s** (rotate in May)", "\u041a\u043b\u044e\u0447 \u00ab%s\u00bb", "~~%s~~", "__%s__ x",
                                  "\u201c%s\u201d, ok", "use \u2014%s\u2026", "ask svc@%s: now", '{"note": "Use %s. Ask Olena."}'])
@pytest.mark.parametrize("key", ["8f3ac1d97be24605a1c7e9d2b46f0813", "3f0c9a52-7d1e-4b86-9c2f-5a7be01d4c39", "Zp4Rk8vWq2Tn6Yx1Bm5Hc9Jd3Ls7Gf0A"])
def test_a_key_is_found_in_prose_whatever_signs_touch_it(text: str, key: str) -> None:
    assert _shown(text % key, key) == "= *** = db.example.com"


@pytest.mark.parametrize("value", ['cs: "Server=db.example.com;User Id=sa;Password=Summer2024"', 'Environment="DB_PASSWORD=Summer2024"',
                                   'environment:\n  - "POSTGRES_PASSWORD=Summer2024"\n'])
@pytest.mark.parametrize("declared", [True, False])
def test_a_closing_quote_of_the_vault_costs_no_answer(value: str, declared: bool) -> None:
    answer = json.dumps({"dsn": "u=svc;p=Summer2024", "rows": [5, 7], "host": "db.example.com"})
    masked = masked_answer(answer, [value, *secret_parts(value, declared=declared)])[1]
    assert masked == {"dsn": "u=svc;p=***", "rows": [5, 7], "host": "db.example.com"}


def test_a_long_secret_is_masked_below_several_escapes_and_soon() -> None:
    from html import escape
    from urllib.parse import quote

    secret = json.dumps({"private_key": PEM, "note": "it's <a> & b/c"})
    for encode in (json.dumps, repr, escape, quote):
        for outer in (json.dumps, quote, escape):
            shown = runner.mask(f"x {outer(encode(secret))} y", [secret])
            assert "***" in shown and len(shown) < 60, (encode, outer)
    value = "a={}" * 16_000
    began = time.process_time()
    masked_answer(json.dumps({"t": "Summer2024 text a: b " * 3_000}), [value, *secret_parts(value, declared=True)])
    assert time.process_time() - began < 8


@pytest.mark.parametrize("form", ["svc:%s", "db.example.com:5432:app:svc:%s", "curl -u svc:%s https://x.example", "svc|%s", "svc/%s@db", "mysql -p%s"])
def test_a_password_with_signs_is_found_behind_a_login(form: str) -> None:
    for password in ("Rt!8vQz2$mXk9%Lp4^Wd", "Zp4Rk8vWq2Tn6Yx1Bm5H", "Summer!Rain$2024x"):
        assert _shown(form % password, password) == "= *** = db.example.com", password


@pytest.mark.parametrize("value", [
    'data:\n  app.json: |\n    {"passwords": ["Summer2024"]}\n', "data:\n  app.yaml: |\n    db:\n      passwords:\n        - Summer2024\n",
    'data:\n  app.toml: |\n    [passwords]\n    db = "Summer2024"\n', 'CFG={"passwords":["Summer2024"]}\nB=1', 'API={"tokens":["Summer2024","b"]}',
    'CFG={"passwords":{"db":"Summer2024"}}', '// settings\n{ "passwords": ["Summer2024"] }', '\n{ // c\n "passwords": ["Summer2024"]}',
    '/* a */ // b\n{\n  "password": {"value": "Summer2024"},\n}',
])
def test_a_format_inside_another_is_read_by_its_parser(value: str) -> None:
    assert _shown(value, "Summer2024") == "= *** = db.example.com"


def test_what_a_name_only_mentions_stays_visible() -> None:
    policy = "password_policy:\n  enabled: true\n  charset: utf8mb4\npasswords:\n  rotate: true\n"
    assert secret_parts(policy, declared=True) == []
    assert secret_parts('{"password_policy": {"charset": "utf8mb4"}}', declared=True) == []
    assert secret_parts("secrets:\n  db_password:\n    file: ./secrets/db.txt\n", declared=True) == []


def test_a_value_that_a_parser_chokes_on_breaks_nothing() -> None:
    for value in ("modulus = 0x" + "f" * 5_000, 'a: "\\UFFFFFFFF"'):
        assert _shown(f"{value}\nPASSWORD={PART}", PART) == "= *** = db.example.com"


def test_the_quote_that_closes_a_word_makes_no_secret_of_it() -> None:
    assert secret_parts("say 'x password=sunshine'", declared=False) == []


def test_a_yaml_text_that_repeats_itself_without_end_is_read_once() -> None:
    bomb = "a: &a [x, x, x, x, x, x, x, x, x]\n" + "".join(f"b{n}: &b{n} [{', '.join([f'*b{n - 1}' if n else '*a'] * 9)}]\n" for n in range(12))
    assert secret_parts(bomb + f"password: {PART}\n", declared=True)[-1:] and _shown(bomb + f"password: {PART}\n", PART) == "= *** = db.example.com"
    assert _shown(f"a: &a [*a, 1]\npassword: {PART}\n", PART) == "= *** = db.example.com"


def test_a_passphrase_ends_at_a_comment_or_with_its_block() -> None:
    assert _shown("password: two words # note\nport: 1", "two words") == "= *** = db.example.com"
    assert "two\n\nwords" in secret_parts("db:\n  password: |\n    two\n\n    words\n  user: svc\n", declared=True)


def test_random_pieces_are_found_in_a_format_nobody_has_named() -> None:
    for piece in ("Qm7xZk91", "k%9!pQ#2x*L"):
        assert _shown(f"<<{piece}>>", piece) == "= *** = db.example.com", piece
    for value in (f"<<{KEY_LIKE[0]}>> then ~~{KEY_LIKE[0]}~~", f"let k = fn({KEY_LIKE[0]});", f"$k{{{KEY_LIKE[0]}}}|x"):
        assert _shown(value, KEY_LIKE[0]) == "= *** = db.example.com", value


def test_a_short_find_cannot_hide_a_longer_one() -> None:
    assert runner.mask("a BEGIN long secret z", ["BEGIN", "BEGIN long secret"]) == "a *** z"
    assert runner.mask("a one two three z", ["one two", "two three"]) == "a *** z"


def test_source_code_and_prose_in_the_vault_hide_no_ordinary_text() -> None:
    root = Path(__file__).parent.parent
    for path in (root / "README.md", root / "README.uk.md", root / "src/turbo_memory_mcp/locks.py", root / "pyproject.toml"):
        text = path.read_text(encoding="utf-8")
        words = [word for word in re.findall(r"[^\W\d_]{4,}", text)]
        shown = runner.mask(" ".join(words), secret_parts(text, declared=False))
        assert "***" not in shown, path


@pytest.mark.parametrize("form", FORMATS)
def test_what_stands_beside_a_password_stays_usable(form: str) -> None:
    value = form % "Qm7xZk91pLw"
    text = "db.example.com 5432 svc sa psql dbname User Id sslmode require SQL Server local prod"
    assert runner.mask(text, [value, *secret_parts(value, declared=True)]) == text


def test_a_password_is_found_below_many_layers() -> None:
    value = f"password={PART}"
    for layer in range(6):
        value = json.dumps({f"layer{layer}": value})
    assert _shown(value, PART) == "= *** = db.example.com"


def test_a_port_is_not_a_password(shell: Shell) -> None:
    shell.world("set_secret", name="UI", value="UI=http://localhost:54321/@studio/ui")
    assert shell.world("start_task", goal="open http://localhost:54321/ and check")["status"] == "ok"
    shell.world("set_secret", name="DEV", value="DEV=http://localhost:5173/app/@vite/client")
    assert shell.world("start_task", goal="open http://localhost:5173/app/ and check")["status"] == "ok"
    assert _shown("postgres://svc:4821/Kq9xZmW2@host/x", "4821/Kq9xZmW2") == "= *** = db.example.com"


def test_a_secret_with_a_quotation_mark_may_reach_over_two_values() -> None:
    assert masked_answer('["<71<K%9", "\\""]', ['<71<K%9"'])[1] == "***"


def test_a_damaged_vault_refuses_the_run(shell: Shell) -> None:
    shell.world("set_secret", name="API_KEY", value=PART)
    shell.save(secrets=["API_KEY"])
    for vault in Path(shell.world.env["TQMEMORY_HOME"]).rglob("vault.tqv"):
        vault.write_bytes(b"")
    assert shell("test", "double")[0] == 2


def test_a_vault_that_cannot_be_read_refuses_the_run(shell: Shell, monkeypatch: pytest.MonkeyPatch) -> None:
    from turbo_memory_mcp.secrets import SecretsStore

    shell.world("set_secret", name="API_KEY", value=PART)
    shell.save(secrets=["API_KEY"])
    monkeypatch.setattr(SecretsStore, "get", lambda *_: (_ for _ in ()).throw(PermissionError("held")))
    code, answer = shell("test", "double")
    assert code == 2 and answer["status"] == "refused"


@pytest.mark.parametrize("separator", ["\n", " "], ids=["lines", "one-line"])
def test_masking_with_a_large_configuration_is_quick(separator: str) -> None:
    value = separator.join(f"SERVICE_{number}_PASSWORD=pw{number * 7919}x{number}&{number}" for number in range(600))
    parts = [value, *secret_parts(value, declared=True)]
    assert sum(map(len, parts)) < 5 * len(value)
    began = time.process_time()
    assert runner.mask(f"a pw7919x1&1 b {'text ' * 2000}", parts).startswith("a *** b")
    assert time.process_time() - began < 8


def test_random_passwords_are_found_in_every_kind_of_configuration() -> None:
    import random
    import string

    dice = random.Random(11)
    signs = [sign for sign in string.printable[:95] if sign not in "\\\"';"]
    for _ in range(150):
        password = "".join(dice.choices(signs, k=24)).strip()
        for value in (
            f"A=1\nDB_PASSWORD={password}\nB=2", f"Server=a;Password={password};X=1", f"Password={password};User Id=sa", f'x {{password="{password}"}}',
            json.dumps({"c": f"Server=a;Password={password};X=1"}),
            f"postgres://svc:{password}@db.example.com/x" if " " not in password else f"password: {password}",
        ):
            assert _shown(value, password) == "= *** = db.example.com", value


def test_the_password_of_a_connection_url_shows_nowhere(shell: Shell) -> None:
    shell.world("set_secret", name="DATABASE_URL", value=f"postgres://svc-reports:{PART}@db.example.com:5432/orders")
    shell.save(code="import json, os, sys, urllib.parse\nurl = urllib.parse.urlparse(os.environ['DATABASE_URL'])\n"
                    "print('login', url.password, 'refused', file=sys.stderr)\nprint(json.dumps([url.hostname, url.username, url.password]))\n",
               output_schema={}, secrets=["DATABASE_URL"], tests=[{"input": {"n": 1}, "expected_output": 1}])
    assert '["db.example.com", "svc-reports", "***"]' in shell("test", "double")[1]["tests"][0]["detail"]
    assert not any(PART in path.read_text(encoding="utf-8") for path in shell.world.store.root.rglob("*") if path.is_file())
    assert shell.world("start_task", goal=f"log in with {PART}")["code"] == "secret_in_payload"
    assert shell.world("start_task", goal="move db.example.com, user svc-reports")["status"] == "ok"


@pytest.mark.parametrize("value", ["a=" * 32_000, "://a:" * 13_000, "://" + "a:" * 32_000, "{" * 60_000, 'a="' * 7_000, "a: " * 21_000,
                                   "a=b;" * 16_000, "token=b&" * 8_000, "a: |\n x\n" * 8_000, "x " * 32_000, json.dumps(["a=b;c=d"] * 6_000),
                                   'a="\\"' * 13_000, "a='b " * 13_000, "a={" * 21_000, "a={}" * 16_000, "a={x}y" * 10_000, 'a="' + '"' * 60_000,
                                   "{a: " * 15_000, "[" * 60_000, '{"a": /* ' * 6_000, 'a="""' * 12_000, "\n".join(f"k{n}: value {n}" for n in range(4_000)),
                                   '{"' + '\\"' * 32_000, " " * 60_000 + "x", "a." * 32_000 + "a = 1", "a={[" * 16_000, 'key="a" ' * 6_000, "--e=a=b " * 8_000, "[a]\nb=1\n" * 7_000],
                         ids=["pairs", "urls", "colons", "braces", "quotes", "yaml", "options", "queries", "blocks", "words", "json",
                              "escapes", "open", "nested", "empty", "groups", "doubled",
                              "flow", "lists", "comments", "triple", "yaml-valid",
                              "json-open", "spaces", "dots", "json-bare", "xml", "arguments", "sections"])
def test_no_vault_value_makes_the_search_for_parts_slow(value: str) -> None:
    began = time.process_time()
    secret_parts(value, declared=True)
    assert time.process_time() - began < 3


def test_a_region_in_the_vault_does_not_block_texts_about_it(shell: Shell) -> None:
    for name in ("us-gov-west-1", "read-only-db-a"):
        shell.world("set_secret", name=f"NAME_{name}", value=name)
    shell.world("set_secret", name="API", value=json.dumps({"tokens": [{"name": "ci", "token": KEY_LIKE[0], "expires_at": "2026-12-31"}]}))
    assert shell.world("start_task", goal="move read-only-db-a to us-gov-west-1 until 2026-12-31")["status"] == "ok"
    assert shell.world("start_task", goal=f"use {KEY_LIKE[0]}")["code"] == "secret_in_payload"


@pytest.mark.parametrize("written", [
    "repr(v)", "json.dumps(v, sort_keys=True)", "json.dumps(v, indent=2)", "json.dumps(v, indent=4)", "json.dumps(v, separators=(',', ':'))",
])
def test_a_json_secret_without_named_parts_is_found_in_every_layout(written: str) -> None:
    secret = '{"site": "alpha-7731",   "door": "bravo-9902"}'
    text = eval(written, {"json": json, "v": json.loads(secret)})
    assert runner.mask(f"got {text} here", [secret]) == "got *** here"


def test_an_answer_that_holds_a_key_file_keeps_the_rest() -> None:
    key = {"private_key": "MIIEvQ-made-up-0123456789", "token": "gx7-made-up-Kq20vLm93Zt", "type": "account"}
    values = [json.dumps(key), *secret_parts(json.dumps(key), declared=False)]
    for indent in (None, 2, 3):
        assert masked_answer(json.dumps({"cfg": key, "result": [1, 2]}, indent=indent), values)[1] == {"cfg": "***", "result": [1, 2]}
    # Stars that the program printed itself are no trace of a secret.
    for text in ('["***", "gx7-made-up-Kq20vLm93Zt"]', '{"a": "***", "a": "***", "b": "gx7-made-up-Kq20vLm93Zt"}'):
        assert masked_answer(text, values)[1] != "***"
    # Nor do they hide that another secret reaches over two values.
    assert masked_answer('["***", "user-1","pass-2"]', ['"user-1","pass-2"'])[1] == "***"


def test_a_value_that_became_a_secret_later_does_not_fail_the_test(shell: Shell) -> None:
    code = "print('{\"from\": \"robot@studio-77.example\", \"n\": 1}')\n"
    shell.save(code=code, output_schema={}, tests=[{"input": {"n": 1}, "expected_output": {"from": "robot@studio-77.example", "n": 1}}])
    assert shell("test", "double")[0] == 0
    shell.world("set_secret", name="SMTP_USER", value="robot@studio-77.example")
    assert shell("test", "double")[0] == 0 and shell.status() == "verified"
    shell.world("delete_secret", name="SMTP_USER")
    shell.save(expected_version=1, code=code.replace('1}', '2}'), output_schema={},
               tests=[{"input": {"n": 1}, "expected_output": {"from": "robot@studio-77.example", "n": 1}}])
    shell.world("set_secret", name="SMTP_USER", value="robot@studio-77.example")
    code_, report = shell("test", "double")
    assert code_ == 1 and report["tests"][0]["detail"] == 'expected {"from": "***", "n": 1}, got {"from": "***", "n": 2}'


def test_a_masked_expected_answer_is_checked_when_it_runs(shell: Shell) -> None:
    """What the mask stands for may have any type, so only the real answer can be held against the schema."""
    assert shell.save(tests=[{"input": {"n": "***"}, "expected_output": {"result": 1}}])["code"] == "invalid_schema"
    shell.world("set_secret", name="CHAT", value="-1009876543210")
    schema = {"properties": {"chat": {"anyOf": [{"type": "integer"}, {"type": "null"}]}, "head": {"minLength": 12}}}
    code = "import json, os\nprint(json.dumps({'chat': int(os.environ['CHAT']), 'head': 'Bearer ' + os.environ['CHAT']}))\n"
    expected = {"chat": "***", "head": "Bearer ***"}
    assert shell.save(code=code, secrets=["CHAT"], output_schema=schema, tests=[{"input": {"n": 1}, "expected_output": expected}])["status"] == "ok"
    assert shell("test", "double")[0] == 0
    schema["properties"]["chat"] = {"type": "string"}
    shell.save(expected_version=1, code=code, secrets=["CHAT"], output_schema=schema, tests=[{"input": {"n": 1}, "expected_output": expected}])
    assert "output_schema" in shell("test", "double")[1]["tests"][0]["detail"]


def test_a_schema_that_names_a_later_secret_does_not_show_it(shell: Shell) -> None:
    shell.save(code="print('\"other\"')\n", output_schema={"enum": ["gx7-made-up-Kq20vLm93Zt"]},
               tests=[{"input": {"n": 1}, "expected_output": "gx7-made-up-Kq20vLm93Zt"}])
    shell.world("set_secret", name="K", value="gx7-made-up-Kq20vLm93Zt")
    code, report = shell("test", "double")
    assert code == 1 and "***" in report["tests"][0]["detail"] and "gx7-made-up" not in json.dumps(report)


def test_a_rewritten_key_file_in_base64_is_masked() -> None:
    import base64

    key = json.dumps({"private_key": "MIIEvQ-made-up-0123456789", "type": "account"}, indent=2)
    for text in (key, json.dumps(json.loads(key))):
        assert runner.mask(base64.b64encode(text.encode()).decode(), [key]) == "***"


def test_a_test_may_mix_masked_and_real_values(shell: Shell) -> None:
    for name, value in (("ONE", "robot@studio-77.example"), ("TWO", "robot@studio-88.example")):
        Path(name).write_text(value, encoding="utf-8")
    shell.world("set_secret", name="ONE", value="robot@studio-77.example")
    code = "import json\nprint(json.dumps({'a': open('ONE').read(), 'b': [open('TWO').read(), 1]}))\n"
    shell.save(code=code, output_schema={}, tests=[{"input": {"n": 1}, "expected_output": {"a": "***", "b": ["robot@studio-88.example", 1]}}])
    assert shell("test", "double")[0] == 0
    shell.world("set_secret", name="TWO", value="robot@studio-88.example")
    assert shell("test", "double")[0] == 0 and shell.status() == "verified"
    Path("TWO").write_text("robot@studio-77.example", encoding="utf-8")  # another secret, masked just the same
    assert shell("test", "double")[0] == 1


ONE, TWO = "robot@studio-77.example", "gx7-made-up-Kq20vLm93Zt"


@pytest.mark.parametrize(("answer", "expected", "same"), [
    (f"from {ONE} to {TWO}!", f"from *** to {TWO}!", True),
    (f"from {ONE} to {TWO}!", f"from {ONE} to ***!", True),
    (f"from {ONE} to {TWO}!", "from *** to ***!", True),
    (f"from {ONE} to {TWO}!", f"from *** to {ONE}!", False),  # the other secret, masked just the same
    (f"from {ONE} to {TWO}!", f"from *** to {TWO}", False),
    (f"from someone to {TWO}!", f"from *** to {TWO}!", False),  # the mask must stand for a secret
    (f"{ONE}", f"***{ONE}", False),
    (f"from {ONE}", "from ", False),  # only the beginning
    (f"from X{ONE} to", "from *** to", False),  # more than a secret under the mask
    (f"{TWO}-{ONE}-x", "***-***-x", True),  # the text between the masks occurs in the first secret too
    (f"{TWO}-{ONE}-{TWO}", f"***-***-{TWO}", True),
    ("q-" * 51 + ONE, "***-***", False),
    ({ONE: 1, "b": TWO}, {"***": 1, "b": TWO}, True),
    ({f"{ONE}/{TWO}": 1}, {f"***/{TWO}": 1}, True),
    ({ONE: 1, "b": TWO}, {ONE: 1, "b": "***"}, True),
    ({ONE: 1, "b": TWO}, {"***": 2, "b": TWO}, False),
    ({ONE: 1, TWO: 2}, {"***": 2}, False),  # two names would fall into one
    ([ONE, True], ["***", 1], False),
])
def test_an_expected_answer_may_mask_any_of_its_secrets(answer: Any, expected: Any, same: bool) -> None:
    assert procedure_cli._as_expected(answer, expected, masker_for(answer, [ONE, TWO])) is same


def test_comparing_a_long_masked_answer_is_quick() -> None:
    secrets = [f"value-{number}-/+=&{number * 7919}'x" for number in range(40)]
    answer = [{"id": number, "text": f"row {secrets[number % 40]}"} for number in range(1500)]
    expected = [{"id": number, "text": "row ***"} for number in range(1500)]
    began = time.process_time()
    assert procedure_cli._as_expected(answer, expected, masker_for(answer, secrets))
    assert time.process_time() - began < 3


def test_a_secret_number_can_be_expected_as_a_mask(shell: Shell) -> None:
    shell.world("set_secret", name="CHAT", value="-1009876543210")
    saved = shell.save(code="import json, os\nprint(json.dumps({'chat': int(os.environ['CHAT'])}))\n", secrets=["CHAT"],
                       output_schema={"type": "object", "properties": {"chat": {"type": "integer"}}},
                       tests=[{"input": {"n": 1}, "expected_output": {"chat": "***"}}])
    assert saved["status"] == "ok" and shell("test", "double")[0] == 0


def test_a_postcondition_sees_the_real_answer(shell: Shell) -> None:
    shell.world("set_secret", name="FOLDER", value="made-file-7x9.txt")
    shell.save(code="import json, sys\nn = json.load(sys.stdin).get('path', 'plain.txt')\nopen(n, 'w').close()\nprint(json.dumps({'path': n}))\n",
               output_schema={}, effects="local", postconditions=[{"output_file": "path"}],
               tests=[{"input": {"n": 1}, "expected_output": {"path": "plain.txt"}}])
    code, answer = shell("run", "double", "--input", '{"n": 1, "path": "made-file-7x9.txt"}')
    assert code == 0 and answer["output"] == {"path": "***"}


def test_masking_does_not_count_against_a_procedure(shell: Shell) -> None:
    shell.world("set_secret", name="CHAT", value="-1009876543210")
    Path("chat.txt").write_text("-1009876543210", encoding="utf-8")
    shell.save(code="import json, sys\nn = json.load(sys.stdin)['n']\nprint(json.dumps({'chat': n if n == 1 else int(open('chat.txt').read())}))\n",
               output_schema={"type": "object", "properties": {"chat": {"type": "integer"}}},
               tests=[{"input": {"n": 1}, "expected_output": {"chat": 1}}])
    for _ in range(3):
        code, answer = shell("run", "double", "--input", '{"n": 2}')
        assert code == 0 and answer["output"] == {"chat": runner.MASK}
    assert shell.status() == "verified"

    shell.save(expected_version=1, code="print('{\"chat\": ' + open('chat.txt').read() + '}')\n", output_schema={"properties": {"chat": {"type": "string"}}},
               tests=[{"input": {"n": 1}, "expected_output": 1}])
    code, report = shell("test", "double")
    assert code == 1 and "hidden" in report["tests"][0]["detail"] and "9876543210" not in json.dumps(report)


def test_a_declared_secret_is_masked_even_when_it_is_short(shell: Shell) -> None:
    shell.world("set_secret", name="PIN", value="482913")
    shell.save(code="import json, os\nprint(json.dumps({'pin': int(os.environ['PIN']), 'n': 7}))\n", output_schema={}, secrets=["PIN"],
               tests=[{"input": {"n": 1}, "expected_output": 1}])
    assert '{"pin": "***", "n": 7}' in shell("test", "double")[1]["tests"][0]["detail"]


def test_only_the_secret_fields_of_a_key_file_are_secrets(shell: Shell) -> None:
    key = {"type": "service_account", "project_id": "demo-project-7781", "private_key": "MIIEvQ-made-up-0123456789",
           "client_email": "robot@demo-project-7781.example", "token_uri": "https://oauth2.example.com/token"}
    shell.world("set_secret", name="GKEY", value=json.dumps(key, indent=2))
    assert shell.world("start_task", goal="deploy demo-project-7781 through https://oauth2.example.com/token")["status"] == "ok"
    for text in ("use MIIEvQ-made-up-0123456789", json.dumps(key), str(key)):
        assert shell.world("start_task", goal=text)["code"] == "secret_in_payload"


def test_a_long_run_of_backslashes_in_a_payload_is_checked_quickly(shell: Shell) -> None:
    shell.world("start_task", goal="work")
    began = time.process_time()
    shell.world("record_observation", expected="x", actual="\\" * 64_000)
    assert time.process_time() - began < 3


def test_many_secrets_do_not_slow_down_masking() -> None:
    secrets = [f"p{number}'ss+w0rd&{number * 7919}" for number in range(60)]
    capture = type("Capture", (), {"truncated": True, "kept": (r"line \u0041 &amp; %20 text " * 2500).encode()})()
    began = time.process_time()
    runner._stream_text(capture, secrets, killed=False)
    assert time.process_time() - began < 4


def test_what_only_looks_like_an_escape_stays() -> None:
    for text in ("&#9999999; x", "&#x110000;", "&nosuchname;", r"\U00110000 y", "100% sure %zz", "a &amp; b"):
        assert runner.mask(text, [ODD_SECRET]) == text
        assert runner.mask(text + ODD_FORMS[0], [ODD_SECRET]) == text + runner.MASK


def test_the_unmasked_output_is_not_part_of_a_printed_outcome() -> None:
    outcome = _execute("import os\nprint(os.environ['T'])\n", secrets={"T": ODD_SECRET})
    assert ODD_SECRET in outcome.raw_stdout and ODD_SECRET not in repr(outcome) + outcome.stdout


def test_a_private_output_file_is_never_readable_by_others(shell: Shell, monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil

    shell.save()
    private = Path("private.json")
    private.write_text("before", encoding="utf-8")
    private.chmod(0o600)
    seen: list[int] = []
    real = shutil.copymode

    def watched(source: Any, target: Any) -> None:
        seen.append(Path(target).stat().st_mode & 0o077)
        real(source, target)

    monkeypatch.setattr("turbo_memory_mcp.procedure_cli.shutil.copymode", watched)
    assert shell("run", "double", "--input", '{"n": 1}', "--output", "private.json")[0] == 0
    assert len(seen) == 1 and (sys.platform == "win32" or seen == [0])


@pytest.mark.parametrize("ending", ["raise RuntimeError(text)", "print(text, 'and more')", "print(text, file=sys.stderr); sys.exit(75)",
                                    "print(text, file=sys.stderr); print('{\"result\": 4}')"])
def test_an_escaped_secret_reaches_no_record(shell: Shell, capsys: pytest.CaptureFixture[str], ending: str) -> None:
    shell.world("set_secret", name="API_KEY", value=ODD_SECRET)
    shell.save(code=f"import json, sys\njson.load(sys.stdin)\ntext = open('answer.txt').read()\n{ending}\n")
    Path("answer.txt").write_text(ODD_FORMS[0], encoding="utf-8")
    shell.world("start_task", goal="double")
    capsys.readouterr()
    main(["procedure", "run", "double", "--input", '{"n": 2}'])
    printed = capsys.readouterr()
    refused = shell.world("finish_task", outcome="failure", outcome_source="human", feedback=f"it said {ODD_FORMS[0]}")
    assert refused["code"] == "secret_in_payload"
    shell.world("finish_task", outcome="failure", outcome_source="human", feedback="it failed")
    brief = shell.world.session("s2")("start_task", goal="double")["brief"]
    part = ODD_FORMS[0][:14]
    assert part not in printed.out + printed.err + brief
    for path in shell.world.store.root.rglob("*"):
        if path.is_file():
            stored = path.read_text(encoding="utf-8", errors="replace")
            assert part not in stored and json.dumps(part)[1:-1] not in stored, path


@pytest.mark.parametrize(("value", "searched"), [
    ("1500.75", False), ("-100000", False), ("1,000,000", False), ("48213377", True),
    ("postgres", False), ("us-east-1", False), ("getUserDataById", False), ("PostgreSQL", False), ("kTqvRzmWpLsX", True),
])
def test_ordinary_words_and_short_numbers_from_the_vault_are_not_looked_for(shell: Shell, value: str, searched: bool) -> None:
    shell.world("set_secret", name="N", value=value)
    answer = shell.world("start_task", goal=f"pay {value} today")
    assert (answer.get("code") == "secret_in_payload") == searched


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX links and devices")
def test_output_keeps_other_names_of_a_file_and_writes_through_a_device(shell: Shell) -> None:
    import subprocess

    shell.save()
    first, second = Path("first.json"), Path("second.json")
    first.write_text("before", encoding="utf-8")
    os.link(first, second)
    assert shell("run", "double", "--input", '{"n": 1}', "--output", "first.json")[0] == 0
    assert json.loads(second.read_text(encoding="utf-8")) == {"result": 2}

    folder = Path("fixed")
    folder.mkdir()
    (folder / "out.json").write_text("before", encoding="utf-8")
    folder.chmod(0o555)
    try:
        assert shell("run", "double", "--input", '{"n": 1}', "--output", "fixed/out.json")[0] == 0
    finally:
        folder.chmod(0o755)
    assert json.loads((folder / "out.json").read_text(encoding="utf-8")) == {"result": 2}

    target = Path("redirected.json")
    with target.open("wb") as stream:
        inode = target.stat().st_ino
        subprocess.run([sys.executable, "-m", "turbo_memory_mcp", "procedure", "run", "double", "--input", '{"n": 1}',
                        "--output", "/dev/stdout"], stdout=stream, check=True, timeout=60)
    assert target.stat().st_ino == inode


def test_a_map_node_does_not_report_the_rule_of_the_same_name(shell: Shell) -> None:
    from world_helpers import NODE

    _learned(shell, "calendar", "doubling")
    evidence = [f"episode:{shell.world.reviewed('ok', outcome='success', task_type='doubling')}"]
    shell.save(evidence=evidence)
    answer = shell.world("update_world_model", episode_ids=[shell.world.reviewed("x", task_type="doubling")],
                         ops=[{"op": "create", "kind": "map_node", "key": "calendar", "content": NODE}])
    assert answer["status"] == "ok" and "procedures_without_these_rules" not in answer
