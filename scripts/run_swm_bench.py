#!/usr/bin/env python3
"""Drive the swm-bench kit with a headless Claude Code agent and account its tokens.

The kit (``bench.py``, ``engine.py``, ``spec/``) is supplied separately and is not
part of this repository. This script supplies what its README asks developers for:
isolated agent sessions, ``runs/usage.csv`` and world-model snapshots.

    run_swm_bench.py learn   --kit KIT --work DIR --run swm --server CMD [--world]
    run_swm_bench.py control --kit KIT --work DIR --run swm --server CMD [--world] --attempt 1
    run_swm_bench.py exam    --kit KIT --work DIR --run swm --server CMD [--world]
    run_swm_bench.py usage   --work DIR

The agent gets the text of TASK.md and nothing else. It runs without the user's
settings, CLAUDE.md, hooks, plugins or other MCP servers, sees only a copy of
``agent_workspace`` and one tqmemory server with its own storage, and may run only
``studio.py``. Nothing here tells it to remember, search or learn.

``learn`` stops the client once ticket 16 is handed out and starts a new session on
the same storage, as the kit requires. ``control`` and ``exam`` each start from a
fresh copy of the storage as it was after ticket 30.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

SNAPSHOTS_AFTER = (5, 15, 20, 30)
RESTART_AFTER = 15
# Calls that store or consolidate knowledge. A model call that makes one counts as learning in
# full, although it often also takes the next step of the work: an upper bound, never flattering.
LEARNING_TOOLS = frozenset(
    {
        "remember_note", "promote_note", "deprecate_note", "link_entities", "unlink_entities",
        "update_world_model", "save_procedure", "consolidation_queue",
    }
)
_NEXT = re.compile(r"studio\.py\s+next\b")
_SUBMIT = re.compile(r"studio\.py\s+submit\b")
_ITEM = re.compile(r'"id":\s*"([TQ]\d+)"')
_PROMPT_TOKEN_KEYS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _start_studio(kit: Path, run: str, phase: str, attempt: int) -> tuple[subprocess.Popen[bytes], int]:
    port = _free_port()
    process = subprocess.Popen(
        [sys.executable, str(kit / "bench.py"), "serve", "--run", run, "--phase", phase,
         "--attempt", str(attempt), "--port", str(port)],
        stdout=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
            return process, port
        except OSError:
            time.sleep(0.1)
    process.kill()
    raise SystemExit("the studio server did not start")


def _done_ids(kit: Path, run: str, phase: str, attempt: int) -> list[str]:
    log = kit / "runs" / f"{run}.{phase}.{attempt}.jsonl"
    if not log.exists():
        return []
    return [json.loads(line)["id"] for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]


def _server_env(args: argparse.Namespace, storage: Path) -> dict[str, str]:
    # A fixed project id: identity otherwise comes from the workspace path, and the
    # storage copied for control must resolve to the project learned in another path.
    env = {"TQMEMORY_HOME": str(storage), "TQMEMORY_PROJECT_ID": "studio"}
    if args.world:
        env["TQMEMORY_WORLD_MODEL"] = "1"
    return env


def _agent_command(args: argparse.Namespace, workspace: Path, storage: Path) -> list[str]:
    server = args.server.split()
    config = {"mcpServers": {"tqmemory": {"command": server[0], "args": server[1:], "env": _server_env(args, storage)}}}
    config_path = storage.parent / f"mcp-{storage.name}.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    command = [
        shutil.which("claude") or "claude", "-p", (workspace / "TASK.md").read_text(encoding="utf-8"),
        "--output-format", "stream-json", "--verbose", "--include-partial-messages",
        "--no-session-persistence",
        "--setting-sources", "project", "--strict-mcp-config", "--mcp-config", str(config_path),
        "--tools", "Bash,Read,Write,Edit",
        "--allowedTools", "Bash(python studio.py:*)", "Bash(python3 studio.py:*)",
        "Bash(turbo-memory-mcp procedure:*)", "Read(./**)", "Write(./**)", "Edit(./**)", "mcp__tqmemory",
        "--model", args.model, "--effort", args.effort,
    ]
    if args.settings:
        command += ["--settings", args.settings]
    return command


def _snapshot(storage: Path, target: Path) -> None:
    """Copy the active elements of the (only) project's world model in the kit's snapshot format."""
    elements: list[dict[str, Any]] = []
    for index_path in sorted((storage / "projects").glob("*/world/index.json")):
        active = json.loads(index_path.read_text(encoding="utf-8"))["elements"]
        for element_id, entry in sorted(active.items()):
            path = index_path.parent / "elements" / element_id / f"v{entry['version']}.json"
            element = json.loads(path.read_text(encoding="utf-8"))
            elements.append(
                {
                    "kind": element["kind"], "key": element["key"], "status": entry["status"],
                    "version": element["version"], "content": element["content"], "evidence": entry["evidence"],
                }
            )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"elements": elements}, ensure_ascii=False, indent=1), encoding="utf-8")


def _runs(event: dict[str, Any], command: re.Pattern[str]) -> bool:
    if event.get("type") != "assistant":
        return False
    return any(
        block.get("type") == "tool_use" and command.search(str(block.get("input", {}).get("command", "")))
        for block in event["message"].get("content", [])
    )


def _result_text(event: dict[str, Any]) -> str:
    if event.get("type") != "user":
        return ""
    return json.dumps(event["message"].get("content"), ensure_ascii=False).replace('\\"', '"')


def _worth_keeping(event: dict[str, Any]) -> bool:
    """Drop the token-by-token deltas; keep what usage accounting and an audit need."""
    if event.get("type") == "stream_event":
        return event["event"]["type"] in {"message_start", "message_delta"}
    return event.get("subtype") != "thinking_tokens"


def _run_session(args: argparse.Namespace, workspace: Path, storage: Path, transcript: Path) -> str:
    """Run one agent session; returns why it ended: ``restart``, ``limit`` or ``done``."""
    env = {**os.environ, "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
    for name in [key for key in env if key.startswith(("TQMEMORY_", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"))]:
        env.pop(name)
    # `turbo-memory-mcp procedure ...` run by the agent must reach the server under test.
    env.update(_server_env(args, storage))
    # The client's shell reads ~/.zshrc, which may put another installed version first on PATH.
    clean = storage.parent / "empty-home-config"
    clean.mkdir(exist_ok=True)
    env["ZDOTDIR"] = str(clean)
    own = Path(args.server.split()[0]).parent
    others = [item for item in env["PATH"].split(os.pathsep) if not (Path(item) / "turbo-memory-mcp").exists()]
    env["PATH"] = os.pathsep.join([str(own), *others])
    process = subprocess.Popen(
        _agent_command(args, workspace, storage), cwd=workspace, env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, text=True, encoding="utf-8", start_new_session=True,
    )
    already = set(_done_ids(args.kit, args.run, args.phase, args.attempt))
    taken: set[int] = set()
    reason = "done"
    assert process.stdout is not None
    with transcript.open("w", encoding="utf-8") as sink:
        for line in process.stdout:
            if not line.startswith("{"):
                sink.write(line)
                continue
            event = json.loads(line)
            if not _worth_keeping(event):
                continue
            sink.write(line)
            sink.flush()
            done = _done_ids(args.kit, args.run, args.phase, args.attempt)
            count = len(done)
            # "After ticket N" is the state in which the agent submits ticket N+1: it has
            # read the review of N and done whatever it does with it.
            if (
                args.phase == "learn" and args.world and count in SNAPSHOTS_AFTER
                and count not in taken and _runs(event, _SUBMIT)
            ):
                taken.add(count)
                _snapshot(storage, args.work / "snapshots" / args.run / f"after_{count:02d}.json")
            handed_out = _ITEM.search(_result_text(event))
            if handed_out is None or handed_out.group(1) in done:
                continue
            if args.phase == "learn" and count == RESTART_AFTER and len(already) < RESTART_AFTER:
                reason = "restart"
            elif args.limit and count - len(already) >= args.limit:
                reason = "limit"
            if reason != "done":
                os.killpg(process.pid, signal.SIGTERM)
                break
    process.wait(timeout=60)
    return reason


def _run_phase(args: argparse.Namespace) -> None:
    root: Path = args.work / args.run
    learned = root / "learned"
    label = args.phase if args.phase == "learn" else f"{args.phase}-{args.attempt}"
    storage = learned if args.phase == "learn" else root / f"storage-{label}"
    workspace = root / label / "studio"
    if args.phase != "learn":
        if not learned.exists():
            raise SystemExit(f"no learned state in {learned}; run the learn phase first")
        if not storage.exists():
            shutil.copytree(learned, storage, ignore=shutil.ignore_patterns("*.lock", "daemon*", "*.sock"))
    if not workspace.exists():
        shutil.copytree(args.kit / "agent_workspace", workspace)
    client = workspace / "studio.py"
    original = (args.kit / "agent_workspace" / "studio.py").read_text(encoding="utf-8")
    storage.mkdir(parents=True, exist_ok=True)
    transcripts = args.work / "transcripts"
    transcripts.mkdir(parents=True, exist_ok=True)
    studio, port = _start_studio(args.kit, args.run, args.phase, args.attempt)
    # Parallel attempts need their own ports. The port goes into the copied client, not into
    # STUDIO_URL: a procedure passes only PATH, HOME and the locale on to the commands it runs.
    client.write_text(original.replace("http://127.0.0.1:8765", f"http://127.0.0.1:{port}"), encoding="utf-8")
    try:
        while True:
            part = len(list(transcripts.glob(f"{args.run}.{args.phase}.{args.attempt}.*.jsonl"))) + 1
            transcript = transcripts / f"{args.run}.{args.phase}.{args.attempt}.{part}.jsonl"
            reason = _run_session(args, workspace, storage, transcript)
            count = len(_done_ids(args.kit, args.run, args.phase, args.attempt))
            print(f"{args.run} {label} session {part}: {reason}, {count} items done", flush=True)
            if reason != "restart":
                break
    finally:
        studio.terminate()
        studio.wait(timeout=10)
    if args.phase == "learn" and args.world and count == SNAPSHOTS_AFTER[-1]:
        _snapshot(storage, args.work / "snapshots" / args.run / f"after_{count:02d}.json")


def _message_tokens(usage: dict[str, Any]) -> int:
    return sum(int(usage.get(key) or 0) for key in (*_PROMPT_TOKEN_KEYS, "output_tokens"))


def _transcript_usage(path: Path) -> list[tuple[str, int, int]]:
    """(item id, task tokens, learning tokens) per item, in order of appearance.

    An item owns every model call made after it was handed out until the next one is;
    what precedes the first item (reading the task, the brief) belongs to the first.
    Cached prompt tokens count like uncached ones, in every mode.
    """
    calls: dict[str, dict[str, Any]] = {}
    order: list[tuple[str, str]] = []
    current = streaming = ""
    fetching = False
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.startswith("{"):
            continue
        event = json.loads(line)
        if event.get("type") == "stream_event":
            inner = event["event"]
            if inner["type"] == "message_start":
                streaming = inner["message"]["id"]
                calls[streaming] = {"usage": dict(inner["message"]["usage"]), "tools": set()}
                order.append((current, streaming))
            else:  # message_delta carries the final cumulative counts
                calls[streaming]["usage"].update(
                    {key: value for key, value in inner.get("usage", {}).items() if isinstance(value, int)}
                )
        elif event.get("type") == "assistant":
            fetching = fetching or _runs(event, _NEXT)
            call = calls.get(event["message"]["id"])
            for block in event["message"].get("content", []):
                if call is not None and block.get("type") == "tool_use":
                    call["tools"].add(str(block["name"]).rsplit("__", 1)[-1])
        elif fetching:
            found = _ITEM.findall(_result_text(event))
            if found:
                current, fetching = found[-1], False
    totals: dict[str, list[int]] = {}
    first = next((item for item, _ in order if item), "")
    for item, message_id in order:
        call = calls[message_id]
        tokens = _message_tokens(call["usage"])
        row = totals.setdefault(item or first, [0, 0])
        row[0] += tokens
        if call["tools"] & LEARNING_TOOLS:
            row[1] += tokens
    return [(item, task, learning) for item, (task, learning) in totals.items() if item]


def _write_usage(args: argparse.Namespace) -> None:
    rows: dict[tuple[str, str, str, str], list[int]] = {}
    for path in sorted((args.work / "transcripts").glob("*.jsonl")):
        run, phase, attempt = path.name.split(".")[:3]
        for item, task, learning in _transcript_usage(path):
            row = rows.setdefault((run, phase, attempt, item), [0, 0])
            row[0] += task
            row[1] += learning
    target = args.kit / "runs" / "usage.csv"
    with target.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["run", "phase", "attempt", "id", "task_tokens", "learning_tokens"])
        for key, value in sorted(rows.items()):
            writer.writerow([*key, *value])
    print(f"{len(rows)} rows -> {target}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("phase", choices=["learn", "control", "exam", "usage"])
    parser.add_argument("--kit", type=Path, required=True, help="a private COPY of the kit; it writes runs/ there")
    parser.add_argument("--work", type=Path, required=True, help="storages, workspaces, transcripts, snapshots")
    parser.add_argument("--run", default="swm")
    parser.add_argument("--attempt", type=int, default=1)
    parser.add_argument("--server", default="turbo-memory-mcp serve")
    parser.add_argument("--world", action="store_true", help="enable the world model in the server under test")
    parser.add_argument("--model", default="opus")
    parser.add_argument("--effort", default="high")
    parser.add_argument("--settings", help="extra client settings (JSON or path), e.g. the documented hooks")
    parser.add_argument("--limit", type=int, default=0, help="stop after this many items (pilot runs)")
    args = parser.parse_args()
    args.kit, args.work = args.kit.resolve(), args.work.resolve()
    if args.phase == "usage":
        _write_usage(args)
    else:
        _run_phase(args)


if __name__ == "__main__":
    main()
